"""预约充电「当前时段」匹配的形态口径（自检第 48 轮）.

`mesh_settings.command` 在「车上已有两个预约时段」时（`extra` 里的
`reserveTimeStatue` 非空），要把用户改动的时刻回填到**正在生效的那一段**。
原实现两处拿原始串做精确比较：

  · `next(s for s in slots if str(s["ReserveStatue"]) == "1")`
    —— `ReserveStatue` 是 `1.0` / `"1.0"` / `" 1 "` 时全都认不出（服务端
      JSON 的小数形态已在第 39/45/47 轮反复实证）→ `StopIteration`；
  · `(active["StartTime"], active["FinishTime"]) != (state[START], state[END])`
    —— `"23:00:00"` / `" 23:00 "` / `"7:00"` 与界面上的 `"23:00"` 不等
      → `ValueError`。

两者最后都被翻成同一句 `HomeAssistantError("无法匹配当前预约时段，未发送")`，
用户看到的是「点了没反应」。另外旧实现只取**第一个**已启用 slot，于是
第二时段生效时（第一时段也启用）改第二时段必然报错。

下面锁三类行为：代号形态、时间形态、以及「按时刻选段」（多启用段不误判）。
"""

from __future__ import annotations

import json
from importlib import import_module

import pytest

from .test_charge_limit_mesh import limit  # noqa: F401  （复用 fake_charge 包 fixture）


def _m():
    return import_module("fake_charge.mesh_settings")


def _state(m):
    return {m.START: "23:00", m.END: "07:00", m.MODE: "2", m.SWITCH: "1"}


def _slots(**over):
    """第一个时段与界面一致（23:00–07:00），第二个时段 12:00–14:00。"""
    first = dict(StartTime="23:00", FinishTime="07:00", ReserveStatue="1")
    second = dict(StartTime="12:00", FinishTime="14:00", ReserveStatue="1")
    first.update(over.get("first", {}))
    second.update(over.get("second", {}))
    return [first, second]


# ------------------------------------------------------------- 状态代号形态

@pytest.mark.parametrize("statue", ["1", 1, 1.0, "1.0", " 1 "])
def test_active_slot_status_forms(limit, statue):
    """`ReserveStatue` 的整数 / 小数形态都要认成「已启用」。"""
    m = _m()
    slots = _slots(first={"ReserveStatue": statue})
    _, data = m.command(m.START, "22:00", _state(m),
                        {"reserveTimeStatue": json.dumps(slots)})
    result = json.loads(data["reserveTimeStatue"])
    assert result[0]["StartTime"] == "22:00"
    assert result[0]["FinishTime"] == "07:00"      # key 是 START，结束不动
    assert result[1] == slots[1]                   # 第二个时段原样保留


@pytest.mark.parametrize("statue", ["0", 0, 0.0, "0.0", None, "", "N/A", "2"])
def test_non_active_slot_is_not_matched(limit, statue):
    """未启用 / 认不出的代号不算「正在生效」→ 仍是明确的拒绝，不瞎写。"""
    m = _m()
    slots = _slots(first={"ReserveStatue": statue})
    with pytest.raises(RuntimeError, match="无法匹配当前预约时段"):
        m.command(m.START, "22:00", _state(m),
                  {"reserveTimeStatue": json.dumps(slots)})


# --------------------------------------------------------------- 时间形态

@pytest.mark.parametrize("slot_start,slot_end", [
    ("23:00", "07:00"),          # 基线
    ("23:00:00", "07:00:00"),    # 带秒段 ★ 旧实现判不匹配
    (" 23:00 ", " 07:00 "),      # 带空白 ★
    ("23:0", "7:00"),            # 单位数小时 ★
])
def test_slot_time_forms_match(limit, slot_start, slot_end):
    m = _m()
    slots = _slots(first={"StartTime": slot_start, "FinishTime": slot_end})
    _, data = m.command(m.START, "22:00", _state(m),
                        {"reserveTimeStatue": json.dumps(slots)})
    result = json.loads(data["reserveTimeStatue"])
    assert result[0]["StartTime"].startswith("22:00")
    assert result[1] == slots[1]


def test_seconds_shape_is_preserved(limit):
    """回填时沿用原 slot 的形态：原带秒段，写回的也带秒段。"""
    m = _m()
    slots = _slots(first={"StartTime": "23:00:00", "FinishTime": "07:00:00"})
    _, data = m.command(m.START, "22:00", _state(m),
                        {"reserveTimeStatue": json.dumps(slots)})
    result = json.loads(data["reserveTimeStatue"])
    assert result[0]["StartTime"] == "22:00:00"
    assert result[0]["FinishTime"] == "07:00:00"


@pytest.mark.parametrize("slot_start", ["23:30", "24:00", "abc", "", None])
def test_unusable_slot_time_is_refused(limit, slot_start):
    m = _m()
    slots = _slots(first={"StartTime": slot_start})
    with pytest.raises(RuntimeError, match="无法匹配当前预约时段"):
        m.command(m.START, "22:00", _state(m),
                  {"reserveTimeStatue": json.dumps(slots)})


# ------------------------------------------------------- 按时刻选段（多启用）

def test_matches_second_active_slot_by_time(limit):
    """两个时段都启用时，改的是**界面上显示的那一段**（旧实现恒取第一段）。"""
    m = _m()
    slots = [
        dict(StartTime="20:00", FinishTime="22:00", ReserveStatue="1"),
        dict(StartTime="23:00", FinishTime="07:00", ReserveStatue="1"),
    ]
    state = _state(m)
    _, data = m.command(m.END, "08:00", state,
                        {"reserveTimeStatue": json.dumps(slots)})
    result = json.loads(data["reserveTimeStatue"])
    assert result[0] == slots[0]                    # 第一段完全不动
    assert result[1]["StartTime"] == "23:00"
    assert result[1]["FinishTime"] == "08:00"


def test_active_slots_without_time_match_is_refused(limit):
    """两段都启用、但界面时刻与两段都不同 → 仍然拒绝（不许猜一段覆盖）。"""
    m = _m()
    slots = [
        dict(StartTime="20:00", FinishTime="22:00", ReserveStatue="1"),
        dict(StartTime="12:00", FinishTime="14:00", ReserveStatue="1"),
    ]
    with pytest.raises(RuntimeError, match="无法匹配当前预约时段"):
        m.command(m.START, "22:00", _state(m),
                  {"reserveTimeStatue": json.dumps(slots)})


def test_state_without_times_is_refused(limit):
    """协商状态里连 START/END 都没有（首次配置）→ 拒绝，不发半截报文。"""
    m = _m()
    slots = _slots()
    state = {m.MODE: "2", m.SWITCH: "1"}
    # 更早的一道守卫先拦（`schedule_body` 的「配置不完整」），报错文案不同但同样是拒绝
    with pytest.raises(RuntimeError, match="未发送"):
        m.command(m.START, "22:00", state,
                  {"reserveTimeStatue": json.dumps(slots)})


def test_seconds_beyond_minute_are_ignored(limit):
    """`23:00:30` 这类秒段不是 00 的形态按分钟比（App 只到分钟）。"""
    m = _m()
    slots = _slots(first={"StartTime": "23:00:30", "FinishTime": "07:00:30"})
    _, data = m.command(m.START, "22:00", _state(m),
                        {"reserveTimeStatue": json.dumps(slots)})
    result = json.loads(data["reserveTimeStatue"])
    assert result[0]["StartTime"] == "22:00:00"


def test_empty_slots_still_use_2026_fields(limit):
    """空时段表（`{"data":"[]"}`）走 reserveStartTime2026 兜底，行为不变。"""
    m = _m()
    state = _state(m)
    extra = {
        "reserveTimeStatue": '{"data":"[]"}',
        "reserveStartTime2026": "23:00",
        "NewReserveFinishTime2026": "07:00",
    }
    _, data = m.command(m.START, "22:00", state, extra)
    assert data["reserveTimeStatue"] is None
    assert data["reserveStartTime"] == "22:00"
    # key 是 START → 2026 镜像字段跟着改成新值（key 不是它时保留原值，见既有用例）
    assert data["reserveStartTime2026"] == "22:00"
    assert data["NewReserveFinishTime2026"] == "07:00"
