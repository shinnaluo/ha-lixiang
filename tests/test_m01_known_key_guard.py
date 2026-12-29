"""M 系下发前的键集自校验（自检第 24 轮）。

`button.py` 的「远程拍照」用的是 X 系 JOB 键 `mobileVehSvm`，而 M 系官方能力表
里拍照是数字键 `"50.0"`（其 cmdData 至今没有静态实证 ⇒ 我方无法下发）。
此前这类键会被原样发到 send-command，由服务端回一个含糊错误码 ——
用户只看到「失败」，既不知道是不支持，也不知道该去哪操作。

本轮在 `_send_command_via_rvc()` 里加白名单：键必须属于
「官方 13 命名键 + 空调家族 5 类键 + 数字键一族」，否则本地直接抛
`LiCommandError(submitted=False)` 并说明「该车型不支持，请到理想 App 操作」。
"""

from __future__ import annotations

import importlib.util
import sys
import types
from pathlib import Path

import pytest

_INTEG = Path(__file__).resolve().parent.parent / "custom_components" / "lixiang_auto"


def _install_ha_stubs() -> None:
    ha = types.ModuleType("homeassistant")
    if not hasattr(ha, "__path__"):
        ha.__path__ = []  # type: ignore[attr-defined]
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
def m01_control():
    return _load("m01_control", _INTEG / "m01_control.py")


def _api(li_api, recorder):
    api = object.__new__(li_api.LiApiClient)
    api._vin = "TESTVIN"
    api._mesh_entry = None
    api._guard = None
    api._last_rts = None

    def _send(key, data, poll=True):
        recorder.append((key, dict(data or {})))
        return {"ok": True, "definitive": True, "resultCode": ""}

    api.send_vehicle_command = _send
    return api


# ───────────────────────── 白名单本身 ─────────────────────────


def test_known_keys_cover_official_13(li_api):
    known = object.__new__(li_api.LiApiClient)._m01_known_keys()
    assert set(li_api.LiApiClient._M01_CMDKEYS) <= known


def test_known_keys_cover_ac_family(li_api):
    known = object.__new__(li_api.LiApiClient)._m01_known_keys()
    assert set(li_api.LiApiClient._M01_AC_FAMILY_KEYS) <= known


def test_known_keys_cover_numeric_family(li_api):
    known = object.__new__(li_api.LiApiClient)._m01_known_keys()
    assert set(li_api.LiApiClient._M01_NUMERIC_KEYS) <= known


def test_numeric_keys_match_official_table(li_api, m01_control):
    """数字键一族必须与官方 commandKeyMap 的取值一致（防漏/防编造）。"""
    official = {v for v in m01_control.OFFICIAL_COMMAND_KEY_MAP.values()
                if v.replace(".", "", 1).isdigit()}
    assert set(li_api.LiApiClient._M01_NUMERIC_KEYS) == official


def test_ac_family_matches_translate_outputs(li_api, m01_control):
    """空调家族键必须覆盖 translate() 可能产出的键（否则空调会被误拦）。"""
    produced = {spec[0] for spec in m01_control.SEAT_MAP.values()}
    produced.add("remote_ac_ctrl_new")
    assert produced <= set(li_api.LiApiClient._M01_AC_FAMILY_KEYS)


def test_x_series_keys_are_not_known(li_api):
    """X 系专有键不能出现在 M 系白名单里（两套协议不能混）。"""
    known = object.__new__(li_api.LiApiClient)._m01_known_keys()
    for x_key in ("mobileVehSvm", "rmCtrl", "cpCtrl", "remoteVehLockControl",
                  "remoteVehWdwControl", "remoteVehPlgControl"):
        assert x_key not in known


# ───────────────────────── 下发路径：拦 / 放 ─────────────────────────


@pytest.mark.parametrize("x_key,label", [
    ("mobileVehSvm", "远程拍照"),
    ("rmCtrl", "后视镜折叠"),
])
def test_unsupported_key_is_blocked_locally(li_api, x_key, label):
    recorder = []
    api = _api(li_api, recorder)
    with pytest.raises(li_api.LiCommandError) as ei:
        api._send_command_via_rvc(x_key, {}, poll=False, timeout=5)
    err = ei.value
    assert err.submitted is False, "本地没发出去 ⇒ 未提交到车辆"
    assert label in str(err), "文案要点名是哪个动作"
    assert "理想" in str(err) and "App" in str(err), "要指路到官方 App"
    assert recorder == [], "被拦的命令不能真的发出去"


def test_unknown_key_message_carries_raw_key(li_api):
    recorder = []
    api = _api(li_api, recorder)
    with pytest.raises(li_api.LiCommandError) as ei:
        api._send_command_via_rvc("totallyUnknownKey", {}, poll=False, timeout=5)
    assert "totallyUnknownKey" in str(ei.value)
    assert recorder == []


@pytest.mark.parametrize("m_key", [
    "fTkC", "remote_ac_ctrl_new", "remote_central_lock_lock",
    "remote_central_lock_unlock", "remote_charging_start",
    "remote_charging_stop", "remote_engine_start", "remote_plg_close",
    "remote_plg_open", "remote_veh_search", "remote_veh_stop_m01",
    "remote_window_close", "remote_window_open",
])
def test_official_keys_pass_through(li_api, m_key):
    recorder = []
    api = _api(li_api, recorder)
    api._send_command_via_rvc(m_key, {}, poll=False, timeout=5)
    assert recorder == [(m_key, {})]


def test_ac_family_key_passes_through(li_api):
    """空调家族的专属键（translate 的产物）也必须在放行之列。"""
    recorder = []
    api = _api(li_api, recorder)
    api._send_command_via_rvc("remote_fl_seat_heat_adjust", {"FLLevel": "2"},
                              poll=False, timeout=5)
    assert recorder and recorder[-1][0] == "remote_fl_seat_heat_adjust"


def test_sentry_numeric_key_passes_through(li_api):
    """哨兵 "55.0" 已接上（有 cmdData）⇒ 不能被新白名单误拦。"""
    recorder = []
    api = _api(li_api, recorder)
    api._send_command_via_rvc("sentinelModeSetting", {"sentinelSwitch": 1},
                              poll=False, timeout=5)
    assert recorder and recorder[-1][0] == "55.0"
    assert recorder[-1][1].get("sentinelSwitch") == 1


def test_guard_sits_after_direction_and_translate(li_api):
    """方向判定后（解锁）仍要过键校验，且键名被换过也认得。"""
    recorder = []
    api = _api(li_api, recorder)
    api._send_command_via_rvc("remoteVehLockControl", {"lockSw": "1"},
                              poll=False, timeout=5)
    assert recorder == [("remote_central_lock_unlock", {})]
