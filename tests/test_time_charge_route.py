"""充电时间实体（time 平台）的通道分流：M 系必须走预约端点，不许被折叠成「开始充电」。

★ 2026-12-26（自检第 10 轮）

背景（两个叠在一起的真问题）：

  ① **通道错**：``time.LiCarTime.async_set_value`` 在未启用 LiMesh 时调
     ``send_command("remote_charge_control")``。X 系会在 ``send_command_raw``
     里的 ``ensure_job_channel_supported`` 直接拒绝（该键属 JOB 通道）——算安全；
     但 **M 系（理想ONE）** 先被 ``_use_send_command_channel()`` 改道到
     ``_send_command_via_rvc``，而 ``_M01_CMDKEY_MAP["remote_charge_control"]``
     = ``"remote_charging_start"``（官方「开始充电」独立 cmdKey），且该键
     不在 ``_M01_CMDDATA_KEYS`` 里 ⇒ cmdData **整段被丢弃**。
     真实后果：车主只想把「充电开始时间」从 23:00 改成 22:00，
     **车会立刻开始充电**，预约时间一点没改；UI 因为乐观更新还显示 22:00
     （最典型的「看着成功」）。

  ② **假值**：同一分支里
     ``start = _vss_raw(...) or "23:00"``、``mode = ... or "2"``、
     ``switch = ... or "1"``、``isContinue: "0"`` 全是硬编码兜底 ——
     车况还没刷新到预约设置时，改个时间会顺手把「充电模式」改成
     低价充电、"预约开关"改成开启、"连续充电"改成关闭。
     （第 4/5 轮在 switch.py / mesh_settings 修过同一类，time.py 是漏网的那处。）

本文件的守卫：
  · M 系 → 走 ``set_charge_appointment_window()``（只覆盖一个字段，
    另一侧时间 / 开关位 / 连续充电按车况原值带回），**绝不**调用 send_command；
  · 另一侧时间或开关状态未知 → 拒绝下发（``submitted=False``，不发送）；
  · X 系未启用 LiMesh → 先报「通道不支持」，不被「配置不完整」抢掉；
  · 源码里不再出现 23:00/08:00/"2"/"1"/isContinue 的硬编码兜底。
"""
from __future__ import annotations

import asyncio
import datetime
import sys
import types
from pathlib import Path

import pytest

from tests.test_charge_readonly import (
    _FakeCoordinator,
    _FakeHass,
    _install_ha_stubs,
    _load,
    VIN,
)

_INTEG = Path(__file__).resolve().parent.parent / "custom_components" / "lixiang_auto"


@pytest.fixture(scope="module")
def mods():
    """加载 li_api + time（放开 require_control，才能测到通道分支）。"""
    _install_ha_stubs()
    pkg = sys.modules.get("lixiang_auto")
    if pkg is None:
        pkg = types.ModuleType("lixiang_auto")
        pkg.__path__ = [str(_INTEG)]
        sys.modules["lixiang_auto"] = pkg
    li_api = _load("li_api")
    gate = _load("gate")
    gate.require_control = lambda f: f
    tmod = _load("time")
    tmod.require_control = lambda f: f
    return {"li_api": li_api, "time": tmod}


# ---------------------------------------------------------------- api 桩


def _api(li_api, vss: dict | None, *, m_series: bool):
    """构造 LiApiClient（object.__new__ 绕过真实 __init__）。"""
    api = object.__new__(li_api.LiApiClient)
    api._vin = VIN
    api._last_vss = vss or {}
    api._sync_update = __import__("unittest.mock", fromlist=["MagicMock"]).MagicMock(
        return_value={"ok": True}
    )
    api._use_send_command_channel = lambda: m_series
    return api


def _vss(start="23:00", end="06:00", on=1, cont="1"):
    vss = {
        "charge_appointment": {"value": on},
        "charge_appointment_start": {"value": start},
        "charge_appointment_end": {"value": end},
    }
    if cont is not None:
        vss["__m01_appt_continue"] = {"value": cont}
    return vss


# ------------------------------------------------- li_api：只覆盖一个字段


def test_window_start_override_keeps_everything_else(mods):
    api = _api(mods["li_api"], _vss(), m_series=True)
    api.set_charge_appointment_window(start="22:00")
    _path, body, what = api._sync_update.call_args[0]
    assert body["reserveStartTime"] == "22:00"
    assert body["NewReserveFinishTime"] == "06:00", "另一侧时间必须原值带回"
    assert body["OrderChargingSwitch"] == "1", "开关位不能猜"
    assert body["isContinue"] == "1", "连续充电设置不能猜"
    assert body["controlType"] == "3" and body["statusControlRequest"] == 255
    assert body["vin"] == VIN
    assert "22:00" in what


def test_window_end_override(mods):
    api = _api(mods["li_api"], _vss(), m_series=True)
    api.set_charge_appointment_window(end="07:30")
    body = api._sync_update.call_args[0][1]
    assert body["reserveStartTime"] == "23:00"
    assert body["NewReserveFinishTime"] == "07:30"


def test_window_normalises_sloppy_input(mods):
    api = _api(mods["li_api"], _vss(), m_series=True)
    api.set_charge_appointment_window(start="9:5")
    assert api._sync_update.call_args[0][1]["reserveStartTime"] == "09:05"


def test_window_refuses_when_other_side_unknown(mods):
    """只知道开始时间、不知道结束时间 → 不能下发（否则整段预约被写坏）。"""
    vss = {"charge_appointment": {"value": 1},
           "charge_appointment_start": {"value": "23:00"}}
    api = _api(mods["li_api"], vss, m_series=True)
    with pytest.raises(mods["li_api"].LiCommandError) as ei:
        api.set_charge_appointment_window(start="22:00")
    api._sync_update.assert_not_called()
    err = ei.value
    assert getattr(err, "submitted", None) is False
    assert "预约" in str(err) and "已取消" in str(err)


def test_window_refuses_when_switch_state_unknown(mods):
    vss = _vss()
    vss.pop("charge_appointment")
    api = _api(mods["li_api"], vss, m_series=True)
    with pytest.raises(mods["li_api"].LiCommandError) as ei:
        api.set_charge_appointment_window(start="22:00")
    api._sync_update.assert_not_called()
    assert getattr(ei.value, "submitted", None) is False


def test_window_refuses_bad_value(mods):
    api = _api(mods["li_api"], _vss(), m_series=True)
    with pytest.raises(mods["li_api"].LiCommandError):
        api.set_charge_appointment_window(start="25:00")
    api._sync_update.assert_not_called()


def test_window_without_iscontinue_does_not_invent(mods):
    api = _api(mods["li_api"], _vss(cont=None), m_series=True)
    api.set_charge_appointment_window(start="22:00")
    assert "isContinue" not in api._sync_update.call_args[0][1]


def test_window_off_appointment_stays_off(mods):
    api = _api(mods["li_api"], _vss(on=0), m_series=True)
    api.set_charge_appointment_window(start="22:00")
    assert api._sync_update.call_args[0][1]["OrderChargingSwitch"] == "0"


def test_strict_hhmm_shapes(mods):
    f = mods["li_api"].strict_hhmm
    assert f('"9:5"') == "09:05"
    assert f("23:00") == "23:00"
    assert f(None) is None
    assert f("abc") is None
    assert f("24:00") is None
    assert f("23:00:00") is None, "三段形态不认（宁可拒绝也不猜）"


# ------------------------------------------- 实体层：M 系分流 / 不误发车控


class _RecordApi:
    """time 实体用的 api 桩：记录走了哪条通道。"""

    def __init__(self, *, m_series: bool, window_kw=None):
        self.mesh_enabled = False
        self._m = m_series
        self.window_kw = window_kw
        self.window_calls: list[dict] = []
        self.send_calls: list[tuple[str, dict]] = []

    def _use_send_command_channel(self):  # noqa: D401 - 与真实 api 同名
        return self._m

    def set_charge_appointment_window(self, **kw):
        self.window_calls.append(kw)
        if self.window_kw is not None:
            raise self.window_kw
        return {"ok": True, "resultCode": "0"}

    def send_command(self, key, data=None, **kw):
        self.send_calls.append((key, data))
        return {"pushState": 5, "resultCode": 0}


def _make_time(mods, api, vss, index: int):
    spec = mods["time"].TIME_ENTITIES[index]
    ent = mods["time"].LiCarTime(
        _FakeCoordinator(vss), api, None, VIN, *spec)
    ent.hass = _FakeHass()
    return ent


def test_m_series_set_start_uses_appointment_endpoint(mods):
    api = _RecordApi(m_series=True)
    ent = _make_time(mods, api, {"scheduled_charge_start": {"value": "23:00"}}, 0)
    asyncio.run(ent.async_set_value(datetime.time(22, 0)))

    assert api.window_calls == [{"start": "22:00"}], "M 系必须只改开始时间"
    assert api.send_calls == [], (
        "绝不能走 send_command —— M 系会把 remote_charge_control 折叠成"
        "「开始充电」并丢掉 cmdData")
    assert ent.native_value == datetime.time(22, 0), "乐观值应为新时间"


def test_m_series_set_end_uses_end_keyword(mods):
    api = _RecordApi(m_series=True)
    ent = _make_time(mods, api, {}, 1)
    asyncio.run(ent.async_set_value(datetime.time(7, 30)))
    assert api.window_calls == [{"end": "07:30"}]
    assert api.send_calls == []


def test_m_series_error_is_labelled_and_optimism_not_applied(mods):
    err = mods["li_api"].LiCommandError(
        "未取到完整的预约充电时间…本次设置已取消", submitted=False)
    api = _RecordApi(m_series=True, window_kw=err)
    ent = _make_time(mods, api, {"scheduled_charge_start": {"value": "23:00"}}, 0)
    with pytest.raises(Exception) as ei:
        asyncio.run(ent.async_set_value(datetime.time(22, 0)))
    assert "充电开始时间" in str(ei.value), "必须带上是哪个部件（label_command_error）"
    assert ent._optimistic is None, "没发出去就不能起乐观更新"


def test_x_series_channel_check_precedes_config_check(mods):
    """X 系未启用 LiMesh：先报「通道不支持」，不是「配置不完整」。"""
    api = _RecordApi(m_series=False)
    ent = _make_time(mods, api, {}, 0)       # VSS 全空
    with pytest.raises(mods["li_api"].LiChannelNotSupported) as ei:
        asyncio.run(ent.async_set_value(datetime.time(22, 0)))
    assert "LiNdn" in str(ei.value) and "不支持" in str(ei.value)
    assert api.send_calls == []


def test_charge_window_refuses_without_values(mods):
    """缺任何一项（模式/开关/时间）都拒绝下发，不拿假值顶上。"""
    api = _RecordApi(m_series=False)
    ent = _make_time(mods, api, {"scheduled_charge_start": {"value": "23:00"}}, 0)
    with pytest.raises(mods["li_api"].LiCommandError) as ei:
        ent._charge_window()
    msg = str(ei.value)
    assert getattr(ei.value, "submitted", None) is False
    for label in ("结束时间", "充电模式", "预约开关"):
        assert label in msg
    assert "已取消" in msg


def test_charge_window_returns_values_when_complete(mods):
    api = _RecordApi(m_series=False)
    vss = {
        "scheduled_charge_start": {"value": '"22:00"'},
        "scheduled_charge_end": {"value": "08:00"},
        "charge_order_mode": {"value": 2},
        "scheduled_charge_switch": {"value": 1},
    }
    ent = _make_time(mods, api, vss, 0)
    assert ent._charge_window() == ("22:00", "08:00", "2", "1")


# --------------------------------------------------------- 源码级反假值守卫


def _set_value_block(mods) -> str:
    """``async_set_value`` + ``_charge_window`` 的函数体源码（去掉 docstring）。

    ★ 必须走 AST 而不是字符串切块：docstring 里为了说明「以前长什么样」
      会引用 ``or "23:00"`` 这类坏写法，按字符串切片会把它算成命中。
    """
    import ast

    tree = ast.parse((_INTEG / "time.py").read_text(encoding="utf-8"))
    chunks = []
    for node in ast.walk(tree):
        if isinstance(node, (ast.AsyncFunctionDef, ast.FunctionDef)) and \
                node.name in ("async_set_value", "_charge_window"):
            body = node.body
            if body and isinstance(body[0], ast.Expr) and \
                    isinstance(body[0].value, ast.Constant) and \
                    isinstance(body[0].value.value, str):
                node.body = body[1:]          # 丢掉 docstring
            chunks.append(ast.unparse(node))
    assert len(chunks) == 2, "async_set_value / _charge_window 都应存在"
    return "\n".join(chunks)


def test_no_hardcoded_start_end_fallbacks(mods):
    block = _set_value_block(mods)
    for bad in ('or "23:00"', "or '23:00'", 'or "08:00"', "or '08:00'"):
        assert bad not in block, f"回调时间不得用假默认值兜底：{bad}"


def test_no_hardcoded_mode_switch_iscontinue(mods):
    block = _set_value_block(mods)
    assert 'or "2"' not in block and "or '2'" not in block, "不能猜充电模式"
    assert 'or "1"' not in block and "or '1'" not in block, "不能猜预约开关"
    assert '"isContinue": "0"' not in block, (
        "isContinue 不能凭空填 0（VSS 无可读来源时就不带，带了就是替车主改成不连续）"
    )
