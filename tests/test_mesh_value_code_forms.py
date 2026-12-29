"""`mesh_settings` 读回来的 0/1/2 代号与回执比对（自检第 49 轮）。

背景：`value()` 除时间/拍照键外把原始值原样往上抛，而服务端同一份 VSS 里的
代号会出现 `1.0` / `"1.0"` / `" 1 "` 形态（第 39/45/47 轮已实证）。后果：
  ① `schedule_body` 守卫 `new[SWITCH] not in ("0","1")` 判「配置不完整，未发送」
     → 车主点预约充电开关 / 改充电模式全被拒；
  ② 侥幸通过的值又原样进 body（`OrderChargingSwitch: "1.0"`）发给车端；
  ③ 「已经是这个值」短路与 30s 确认窗口的裸串比较恒不等 → 明明已生效，
     30s 后仍报「未确认车辆状态变化，未重发」。
"""
import asyncio
from importlib import import_module
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest

from .test_charge_limit_mesh import ability, limit  # noqa: F401  (fixture 复用)

START = "scheduled_charge_start"
END = "scheduled_charge_end"
MODE = "charge_order_mode"
SWITCH = "scheduled_charge_switch"


@pytest.fixture
def m(limit):  # noqa: F811
    return import_module("fake_charge.mesh_settings")


# --------------------------------------------------------------------------
# value()：代号归一
# --------------------------------------------------------------------------
FORMS = [
    ("1", "1"),
    (1, "1"),
    (1.0, "1"),
    ("1.0", "1"),
    (" 1 ", "1"),
    ("1  ", "1"),
    ('"1"', "1"),
    (True, "1"),
    (False, "0"),
    ("true", "1"),
    ("TRUE", "1"),
    ("False", "0"),
    (0, "0"),
    (0.0, "0"),
    ("0.0", "0"),
    (2, "2"),
    ("2.0", "2"),
    (None, None),
    ("on", "on"),
    ("N/A", "N/A"),
    ("", ""),
]


@pytest.mark.parametrize(
    "key", ["scheduled_charge_switch", "charge_order_mode", "battery_insulation"],
)
@pytest.mark.parametrize("raw,expected", FORMS)
def test_value_normalizes_code(m, key, raw, expected):
    assert m.value(key, {"value": raw}) == expected


def test_value_keeps_time_keys(m):
    assert m.value(START, {"value": "23:00"}) == "23:00"
    # 带秒段 / 带空白仍按原规则判无效（本轮不扩大范围）
    assert m.value(START, {"value": "23:00:00"}) is None
    assert m.value(START, {"value": " 23:00 "}) is None
    assert m.value(END, {"value": None}) is None


def test_value_keeps_photo_key(m):
    assert m.value("svm_filekey", {"value": "0"}) is None
    assert m.value("svm_filekey", {"value": "null"}) is None
    assert m.value("svm_filekey", {"value": "abc.jpg"}) == "abc.jpg"


def test_value_unwraps_sentry_json(m):
    assert m.value("sentry_switch", {"value": '{"sentinelSwitch": 2.0}'}) == "2"
    assert m.value("sentry_switch", {"value": {"sentinelSwitch": " 1 "}}) == "1"
    assert m.value("sentry_switch", {"value": "not json"}) is None


# --------------------------------------------------------------------------
# schedule_body：从 `.0` 形态读回的状态不再被判「配置不完整」
# --------------------------------------------------------------------------
def test_schedule_body_accepts_normalized_codes(m):
    raw = {
        START: {"value": "23:00"},
        END: {"value": "07:00"},
        MODE: {"value": "2.0"},
        SWITCH: {"value": 1.0},
    }
    state = {k: m.value(k, sig) for k, sig in raw.items()}
    body = m.schedule_body(SWITCH, "0", state)
    assert body["OrderChargingSwitch"] == "0"
    assert body["OrderChargingMode"] == "2"
    assert body["reserveStartTime"] == "23:00"
    assert body["NewReserveFinishTime"] == "07:00"


def test_schedule_body_still_refuses_unknown_codes(m):
    state = {START: "23:00", END: "07:00", MODE: "on", SWITCH: "1"}
    with pytest.raises(RuntimeError, match="配置不完整"):
        m.schedule_body(SWITCH, "0", state)


# --------------------------------------------------------------------------
# 比对助手
# --------------------------------------------------------------------------
@pytest.mark.parametrize(
    "observed,target,expected",
    [
        ("1", "1", True),
        ("1.0", "1", True),
        (1, "1", True),
        (" 1 ", "1", True),
        (1.0, "1", True),
        ("2", "1", False),
        ("0.0", "1", False),
        (None, "1", False),
        ("on", "on", True),
        ("on", "1", False),
        ("23:00", "23:00", True),
        ("23:00", "23:00:00", False),
        (None, None, True),
    ],
)
def test_same_code(m, observed, target, expected):
    assert m._same_code(observed, target) is expected


@pytest.mark.parametrize(
    "observed,target,expected",
    [
        ("1", "1", True),
        ("2", "1", True),
        ("2.0", "1", True),
        (" 2 ", "1", True),
        ("0", "1", False),
        (None, "1", False),
        ("0", "0", True),
        ("2", "0", False),
        ("2.0", "0", False),
    ],
)
def test_sentry_matches(m, observed, target, expected):
    assert m._sentry_matches(observed, target) is expected


# --------------------------------------------------------------------------
# _apply：已设置短路 / 30s 确认窗口
# --------------------------------------------------------------------------
def _patch_sleep(monkeypatch, polls=20):
    """让确认循环不真的等 4s；超次数抛 TimeoutError —— 反证时不会无限自旋。"""
    monkeypatch.setattr(
        asyncio, "sleep", AsyncMock(side_effect=[None] * polls + [TimeoutError]))


def _entity(m, polls, target_key, hass_data=None):
    hass_data = hass_data or {"lixiang_auto": {"E1": {"ability": ability()}}}
    api = MagicMock(mesh_enabled=True)
    api._guard = SimpleNamespace(snapshot=lambda: "ticket")
    api.poll.side_effect = polls
    api._mesh_command.return_value = {"ok": True, "pushState": 5}

    async def _run(fn, *args):
        return fn(*args)

    coord = MagicMock()
    coord.data = {"vss": {}}
    coord._entry = SimpleNamespace(entry_id="E1")
    return SimpleNamespace(
        hass=SimpleNamespace(async_add_executor_job=_run, data=hass_data),
        coordinator=coord,
        _api=api,
        _last_result=None,
        _optimistic_on=None,
        _optimistic=None,
        async_write_ha_state=MagicMock(),
    )


def _scheduled_read(m, switch="0.0", mode="2.0", start="23:00", end="07:00"):
    """schedule 类设置的第二次 poll：四个 SCHEDULE 信号（用真实 SIGNALS 路径）。"""
    raw = {START: start, END: end, MODE: mode, SWITCH: switch}
    return {
        "vss": {
            m.SIGNALS[k].path: {"value": v} for k, v in raw.items()
        }
    }


def test_apply_sentry_confirmed_with_decimal_code(m, monkeypatch):
    _patch_sleep(monkeypatch)
    path = m.SIGNALS["sentry_switch"].path
    e = _entity(m, [
        {"vss": {path: {"value": {"sentinelSwitch": 0}}}},
        {"vss": {path: {"value": '{"sentinelSwitch": 2.0}'}}},
    ], "sentry_switch")
    asyncio.run(m._apply(e, "sentry_switch", "1"))
    assert e._last_result == {"status": "confirmed"}
    e._api._mesh_command.assert_called_once()


def test_apply_sentry_already_set_from_decimal_code(m):
    path = m.SIGNALS["sentry_switch"].path
    e = _entity(m, [
        {"vss": {path: {"value": {"sentinelSwitch": "1.0"}}}},
    ], "sentry_switch")
    asyncio.run(m._apply(e, "sentry_switch", "1"))
    assert e._last_result == {"status": "already_set"}
    e._api._mesh_command.assert_not_called()


def test_apply_generic_confirmed_with_decimal_code(m, monkeypatch):
    _patch_sleep(monkeypatch)
    path = m.SIGNALS["battery_insulation"].path
    e = _entity(m, [
        {"vss": {path: {"value": "0.0"}}},
        {"vss": {path: {"value": 1.0}}},
    ], "battery_insulation")
    asyncio.run(m._apply(e, "battery_insulation", "1"))
    assert e._last_result == {"status": "confirmed"}


def test_apply_generic_already_set_from_decimal_code(m):
    path = m.SIGNALS["battery_insulation"].path
    e = _entity(m, [{"vss": {path: {"value": " 1 "}}}], "battery_insulation")
    asyncio.run(m._apply(e, "battery_insulation", 1))
    assert e._last_result == {"status": "already_set"}
    e._api._mesh_command.assert_not_called()


def test_apply_schedule_switch_accepts_decimal_codes(m, monkeypatch):
    _patch_sleep(monkeypatch)
    hass_data = {"lixiang_auto": {"E1": {"ability": ability()}}}
    e = _entity(m, [], "scheduled_charge_switch", hass_data)
    e._api.poll.side_effect = [
        {"vss": {p: {"value": None} for p in m.EXTRA.values()}},
        _scheduled_read(m),
        {"vss": {m.SIGNALS[SWITCH].path: {"value": "1.0"}}},
    ]
    asyncio.run(m._apply(e, SWITCH, "1"))
    assert e._last_result == {"status": "confirmed"}
    cmd, data = e._api._mesh_command.call_args[0][:2]
    assert cmd == "remote_charge_control"
    # 代号归一后再进 body，不把 "2.0"/"1.0" 发给车端
    assert data["OrderChargingMode"] == "2"
    assert data["OrderChargingSwitch"] == "1"
    assert data["reserveStartTime"] == "23:00"
    assert data["NewReserveFinishTime"] == "07:00"
