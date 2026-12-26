"""M 系「预约充电」开关切换：请求体完整性 + 不许拿假默认值覆盖用户预约。

★ 2026-12-26（自检第 4 轮）
  `LiApiClient.set_charge_appointment()` 是理想ONE（M 系）专属的同步 HTTP 端点，
  只改开关位，模式/起止时间必须**带当前值**，否则服务端会把车主设的预约清掉。
  此前实现有两个真问题：

  ① **假默认值**：`start/end 取不到就 or "00:00"` → 车况快照还没到（首次刷新未
     完成 / real-time-state 失败）时点开关，会把 `00:00–00:00` 写进服务端，
     用户预约被清零，而界面看起来是成功的。
  ② **isContinue 没带**：real-time-state 的 appointmentTime 里本来就有
     `isContinue`（见 m01_state.py 的实测注释），旧实现整段丢掉 → 服务端的
     「连续充电」被重置成默认值。现在 m01_state 映射成内部键
     `__m01_appt_continue`，li_api 原值带回。

  另：`_appt` 读出来从未使用（死代码），已删除。
"""
from __future__ import annotations

import importlib.util
import sys
import types
from pathlib import Path
from unittest.mock import MagicMock

import pytest

_INTEG = Path(__file__).resolve().parent.parent / "custom_components" / "lixiang_auto"


def _install_ha_stubs() -> None:
    ha = types.ModuleType("homeassistant")
    sys.modules["homeassistant"] = ha

    def _sub(name: str, **attrs):
        m = sys.modules.get(name) or types.ModuleType(name)
        for k, v in attrs.items():
            setattr(m, k, v)
        sys.modules[name] = m
        return m

    class _Base:
        def __init__(self, *a, **k):
            pass

    _sub("homeassistant.core", HomeAssistant=_Base, callback=lambda f: f)
    _sub("homeassistant.const", PERCENTAGE="%", UnitOfTemperature=types.SimpleNamespace())
    _sub("homeassistant.config_entries", ConfigEntry=_Base)
    _sub("homeassistant.exceptions", HomeAssistantError=Exception)
    for extra in ("homeassistant.helpers", "homeassistant.util", "homeassistant.util.dt"):
        _sub(extra)


def _load(name: str, path: Path):
    _install_ha_stubs()
    pkg = sys.modules.get("lixiang_auto")
    if pkg is None:
        pkg = types.ModuleType("lixiang_auto")
        pkg.__path__ = [str(_INTEG)]
        sys.modules["lixiang_auto"] = pkg
    mod_name = f"lixiang_auto.{name}"
    if mod_name in sys.modules:
        return sys.modules[mod_name]
    spec = importlib.util.spec_from_file_location(mod_name, path)
    mod = importlib.util.module_from_spec(spec)
    sys.modules[mod_name] = mod
    spec.loader.exec_module(mod)
    return mod


@pytest.fixture(scope="module")
def li_api():
    return _load("li_api", _INTEG / "li_api.py")


@pytest.fixture(scope="module")
def m01_state():
    return _load("m01_state", _INTEG / "m01_state.py")


def _api(li_api, vss: dict | None):
    api = object.__new__(li_api.LiApiClient)
    api._vin = "TESTVIN"
    api._last_vss = vss or {}
    api._sync_update = MagicMock(return_value={"ok": True})
    return api


def _full_vss(cont: str | None = "1") -> dict:
    vss = {
        "charge_appointment": {"value": 1},
        "charge_appointment_start": {"value": "23:00"},
        "charge_appointment_end": {"value": "06:00"},
    }
    if cont is not None:
        vss["__m01_appt_continue"] = {"value": cont}
    return vss


# ---------------------------------------------------------------- 请求体完整性

def test_full_snapshot_carries_schedule_and_iscontinue(li_api):
    api = _api(li_api, _full_vss("1"))
    api.set_charge_appointment(True)
    _path, body, _what = api._sync_update.call_args[0]
    assert body["OrderChargingSwitch"] == "1"
    assert body["reserveStartTime"] == "23:00"
    assert body["NewReserveFinishTime"] == "06:00"
    assert body["isContinue"] == "1", "必须原值带回「连续充电」，否则被服务端重置"
    assert body["controlType"] == "3"
    assert body["statusControlRequest"] == 255


def test_iscontinue_false_kept(li_api):
    api = _api(li_api, _full_vss("0"))
    api.set_charge_appointment(False)
    body = api._sync_update.call_args[0][1]
    assert body["isContinue"] == "0"


def test_iscontinue_absent_not_invented(li_api):
    """车况里没有 isContinue 时不能凭空填 0（那一样是在改用户设置）。"""
    api = _api(li_api, _full_vss(None))
    api.set_charge_appointment(True)
    body = api._sync_update.call_args[0][1]
    assert "isContinue" not in body
    assert body["reserveStartTime"] == "23:00"


# ------------------------------------------------- 缺快照时绝不用 00:00 覆盖

def test_enable_without_snapshot_refuses(li_api):
    api = _api(li_api, {})
    with pytest.raises(li_api.LiCommandError) as ei:
        api.set_charge_appointment(True)
    api._sync_update.assert_not_called()
    err = ei.value
    assert getattr(err, "submitted", None) is False, "未发出的命令必须标 submitted=False"
    assert "预约" in str(err) and "00:00" in str(err)


def test_enable_with_bad_time_refuses(li_api):
    vss = {"charge_appointment": {"value": 0},
           "charge_appointment_start": {"value": "abc"},
           "charge_appointment_end": {"value": "06:00"}}
    api = _api(li_api, vss)
    with pytest.raises(li_api.LiCommandError):
        api.set_charge_appointment(True)
    api._sync_update.assert_not_called()


def test_hhmm_normalised(li_api):
    vss = {"charge_appointment_start": {"value": '"9:5"'},
           "charge_appointment_end": {"value": "06:00"}}
    api = _api(li_api, vss)
    api.set_charge_appointment(True)
    body = api._sync_update.call_args[0][1]
    assert body["reserveStartTime"] == "09:05"


def test_disable_without_snapshot_still_sends_without_times(li_api):
    """关闭是安全的：照发，但不带时间字段（不带就不写坏，也绝不填 00:00）。"""
    api = _api(li_api, {})
    api.set_charge_appointment(False)
    body = api._sync_update.call_args[0][1]
    assert body["OrderChargingSwitch"] == "0"
    assert "reserveStartTime" not in body and "NewReserveFinishTime" not in body


# ---------------------------------------------------- m01_state 映射 isContinue

def test_m01_maps_iscontinue(m01_state):
    res = {"chargeSetting": {"appointmentTime": {
        "chargeOnOff": 0, "startTime": "23:00", "endTime": "06:00", "isContinue": True}}}
    vss = m01_state.map_realtime_state(res)
    assert vss["__m01_appt_continue"]["value"] == "1"
    assert vss["charge_appointment"]["value"] == 0


def test_m01_iscontinue_false_and_absent(m01_state):
    res = {"chargeSetting": {"appointmentTime": {
        "chargeOnOff": 0, "startTime": "23:00", "endTime": "06:00", "isContinue": False}}}
    assert m01_state.map_realtime_state(res)["__m01_appt_continue"]["value"] == "0"
    res2 = {"chargeSetting": {"appointmentTime": {
        "chargeOnOff": 0, "startTime": "23:00", "endTime": "06:00"}}}
    assert "__m01_appt_continue" not in m01_state.map_realtime_state(res2)
