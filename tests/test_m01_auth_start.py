"""M 系「授权驾驶」不能折成「寻车」（自检第 23 轮）。

X 系与 M 系都会用到 `remoteVehAuth`，但含义靠 **cmdKey → 官方 M 系键** 落地：

  · X 系 `button.py`「授权驾驶」的 cmdKey 就是 `remoteVehAuth`，
    App 实现类 XHttpRemoteStartControl（= 远程启动 / 授权驾驶）
  · M 系官方表 `m01_control.OFFICIAL_COMMAND_KEY_MAP`：
    `LXVehicleControlTypeRemoteStart` → `remote_engine_start`，
    而 `remote_engine_start` 正是官方 13 键 `_M01_CMDKEYS` 之一

此前 `_M01_CMDKEY_MAP["remoteVehAuth"] = "remote_veh_search"`（注释写「无专属键，
复用寻车」）⇒ 理想ONE 上点「授权驾驶」只会鸣笛寻车、根本不上电启动，
而 `remote_engine_start` 从未被任何平台发过（死键）。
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


@pytest.fixture(scope="module")
def m01_direction():
    return _load("m01_direction", _INTEG / "m01_direction.py")


def _api(li_api, recorder):
    api = object.__new__(li_api.LiApiClient)
    api._vin = "TESTVIN"
    api._mesh_entry = None
    api._guard = None

    def _send(key, data, poll=True):
        recorder.append((key, dict(data or {})))
        return {"ok": True, "definitive": True, "resultCode": ""}

    api.send_vehicle_command = _send
    return api


# ───────────────────────── 映射表本身 ─────────────────────────


def test_auth_key_maps_to_remote_engine_start(li_api):
    assert li_api.LiApiClient._M01_CMDKEY_MAP["remoteVehAuth"] == "remote_engine_start"


def test_auth_key_no_longer_folds_into_search(li_api):
    """回归护栏：不能退回「复用寻车」的老写法。"""
    assert li_api.LiApiClient._M01_CMDKEY_MAP["remoteVehAuth"] != "remote_veh_search"


def test_search_key_still_maps_to_search(li_api):
    """寻车本身不能被误伤（`remoteVehSearch` 仍走 remote_veh_search）。"""
    assert li_api.LiApiClient._M01_CMDKEY_MAP["remoteVehSearch"] == "remote_veh_search"


def test_engine_start_is_official_m01_key(li_api):
    assert "remote_engine_start" in li_api.LiApiClient._M01_CMDKEYS


def test_official_table_agrees(li_api, m01_control):
    """跨表一致性：m01_control 官方表里 RemoteStart 也是 remote_engine_start。"""
    assert (m01_control.OFFICIAL_COMMAND_KEY_MAP["LXVehicleControlTypeRemoteStart"]
            == li_api.LiApiClient._M01_CMDKEY_MAP["remoteVehAuth"])


def test_every_mapped_target_is_an_official_key(li_api):
    """映射目标必须落在官方键集内（否则就是把不存在的键发出去）。

    例外：`"55.0"` 是官方数字型 commandKey（哨兵），不进命名键清单。
    """
    allowed = set(li_api.LiApiClient._M01_CMDKEYS) | {"55.0"}
    stray = {k: v for k, v in li_api.LiApiClient._M01_CMDKEY_MAP.items()
             if v not in allowed}
    assert not stray, f"映射到了非官方 M 系键: {stray}"


def test_auth_not_taken_over_by_direction_table(m01_direction):
    """授权驾驶不是开/关成对动作，方向判定不该接管它。"""
    assert m01_direction.resolve_key("remoteVehAuth", {}) is None
    assert m01_direction.resolve_key("remoteVehAuth", None) is None


# ───────────────────────── 出口真的换键 ─────────────────────────


def test_send_path_uses_engine_start(li_api):
    recorder = []
    api = _api(li_api, recorder)
    api._send_command_via_rvc("remoteVehAuth", {}, poll=False, timeout=5)
    assert recorder == [("remote_engine_start", {})]


def test_send_path_drops_x_series_cmddata(li_api):
    """M 系 remote_engine_start 不带 cmdData（不在 _M01_CMDDATA_KEYS）。"""
    assert "remote_engine_start" not in li_api.LiApiClient._M01_CMDDATA_KEYS
    recorder = []
    api = _api(li_api, recorder)
    api._send_command_via_rvc("remoteVehAuth", {"authType": "1"}, poll=False, timeout=5)
    assert recorder == [("remote_engine_start", {})]


def test_send_path_search_still_search(li_api):
    """同一出口里寻车仍发 remote_veh_search（键名映射没被整体改写）。"""
    recorder = []
    api = _api(li_api, recorder)
    api._send_command_via_rvc("remoteVehSearch", {"searchType": "0"}, poll=False, timeout=5)
    assert recorder == [("remote_veh_search", {})]
