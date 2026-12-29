"""M 系开/关成对动作的方向判定（自检第 22 轮）。

X 系用「同一个 cmdKey + 位置/开关值」区分方向；M 系是**两个独立 cmdKey**、
且这两个键不带 cmdData。若只做键名映射（`_M01_CMDKEY_MAP`），
`remoteVehLockControl` 恒被折成 `remote_central_lock_lock` ⇒
点「解锁」实际落锁、关窗变开窗、关尾门变开尾门。

本文件锁两件事：
① `m01_direction.resolve_key()` 的方向判据（纯函数）；
② `_send_command_via_rvc()` 真的用了它（否则又是一张死表）。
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
def direction():
    return _load("m01_direction", _INTEG / "m01_direction.py")


@pytest.fixture(scope="module")
def li_api():
    return _load("li_api", _INTEG / "li_api.py")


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


# ───────────────────────────── 纯函数：方向判据 ─────────────────────────────


@pytest.mark.parametrize("lock_sw", ["1", 1, "true", "UNLOCK", "unlocked"])
def test_lock_sw_one_is_unlock(direction, lock_sw):
    """`lock.py` 实测：lockSw "1" = 解锁 → 必须走 remote_central_lock_unlock。"""
    assert direction.resolve_key(
        "remoteVehLockControl", {"lockSw": lock_sw}) == "remote_central_lock_unlock"


@pytest.mark.parametrize("lock_sw", ["0", 0, "false", None, ""])
def test_lock_sw_zero_or_blank_is_lock(direction, lock_sw):
    assert direction.resolve_key(
        "remoteVehLockControl", {"lockSw": lock_sw}) == "remote_central_lock_lock"


def test_lock_without_data_defaults_to_lock(direction):
    """缺 cmdData 时按「正向」（落锁）——不能凭空解锁。"""
    assert direction.resolve_key("remoteVehLockControl", None) == "remote_central_lock_lock"
    assert direction.resolve_key("remoteVehLockControl", {}) == "remote_central_lock_lock"


def test_windows_all_zero_is_close(direction):
    data = {"flWindPosi": "0", "frWindPosi": "0",
            "rlWindPosi": "0", "rrWindPosi": "0"}
    assert direction.resolve_key("remoteVehWdwControl", data) == "remote_window_close"


def test_windows_open_position_is_open(direction):
    data = {"flWindPosi": "99", "frWindPosi": "99",
            "rlWindPosi": "99", "rrWindPosi": "99"}
    assert direction.resolve_key("remoteVehWdwControl", data) == "remote_window_open"


def test_windows_partial_open_is_open(direction):
    """部分开度（如 40）也是「开」，不能因为不是 99 就判成关。"""
    data = {"flWindPosi": "40", "frWindPosi": "0",
            "rlWindPosi": "0", "rrWindPosi": "0"}
    assert direction.resolve_key("remoteVehWdwControl", data) == "remote_window_open"


def test_windows_single_window_close(direction):
    """单窗关闭（只带一个位置字段）也要判成关。"""
    assert direction.resolve_key(
        "remoteVehWdwControl", {"flWindPosi": "0"}) == "remote_window_close"


def test_windows_unparsable_value_is_not_close(direction):
    """脏值不能当成「关」——关窗是会让车动作的，宁可报开。"""
    assert direction.resolve_key(
        "remoteVehWdwControl", {"flWindPosi": "closed"}) == "remote_window_open"


def test_trunk_plg_posi(direction):
    assert direction.resolve_key(
        "remoteVehPlgControl", {"plgPosi": "100"}) == "remote_plg_open"
    assert direction.resolve_key(
        "remoteVehPlgControl", {"plgPosi": "0"}) == "remote_plg_close"


@pytest.mark.parametrize("side", ["lSlidingDoor", "rSlidingDoor"])
def test_sliding_door(direction, side):
    """滑门与尾门共用 remoteVehPlgControl，靠字段名区分。"""
    assert direction.resolve_key(
        "remoteVehPlgControl", {side: "100"}) == "remote_plg_open"
    assert direction.resolve_key(
        "remoteVehPlgControl", {side: "0"}) == "remote_plg_close"


@pytest.mark.parametrize("key", [
    "remoteVehACSmartControl", "remote_charge_control", "sentinelModeSetting",
    "cpCtrl", "rmCtrl", "ssCtrl", None, "",
])
def test_non_paired_commands_return_none(direction, key):
    """非成对动作不接管，交给 `_M01_CMDKEY_MAP` 原逻辑。"""
    assert direction.resolve_key(key, {"any": "1"}) is None


def test_direction_table_covers_all_paired_keys(direction, li_api):
    """方向表里的 M 键必须都在官方 M 系 cmdKey 全集里。"""
    known = set(li_api.LiApiClient._M01_CMDKEYS)
    for forward, reverse in direction.DIRECTIONAL_ROUTES.values():
        assert forward in known, f"{forward} 不在 _M01_CMDKEYS"
        assert reverse in known, f"{reverse} 不在 _M01_CMDKEYS"


def test_no_duplicate_inverse_table_in_li_api(li_api):
    """成对表只留一份（`_M01_CMDKEY_INVERSE` 已迁走，避免两份漂移）。"""
    assert not hasattr(li_api.LiApiClient, "_M01_CMDKEY_INVERSE")


# ─────────────────────── 接线：出口真的按方向换键 ───────────────────────


def test_rvc_lock_sw_one_sends_unlock(li_api):
    sent: list = []
    api = _api(li_api, sent)
    api._send_command_via_rvc("remoteVehLockControl", {"lockSw": "1"},
                              poll=False, timeout=1)
    assert sent and sent[0][0] == "remote_central_lock_unlock"
    assert sent[0][1] == {}, "M 系这些键不带 cmdData，位置值必须丢掉"


def test_rvc_lock_sw_zero_sends_lock(li_api):
    sent: list = []
    api = _api(li_api, sent)
    api._send_command_via_rvc("remoteVehLockControl", {"lockSw": "0"},
                              poll=False, timeout=1)
    assert sent[0][0] == "remote_central_lock_lock"


def test_rvc_window_close_sends_close(li_api):
    sent: list = []
    api = _api(li_api, sent)
    api._send_command_via_rvc("remoteVehWdwControl",
                              {"flWindPosi": "0", "frWindPosi": "0",
                               "rlWindPosi": "0", "rrWindPosi": "0"},
                              poll=False, timeout=1)
    assert sent[0][0] == "remote_window_close"


def test_rvc_trunk_close_sends_close(li_api):
    sent: list = []
    api = _api(li_api, sent)
    api._send_command_via_rvc("remoteVehPlgControl", {"plgPosi": "0"},
                              poll=False, timeout=1)
    assert sent[0][0] == "remote_plg_close"


def test_rvc_ac_still_goes_through_translate(li_api):
    """空调等非成对命令仍走原映射（remote_ac_ctrl_new），不被方向表改动。"""
    sent: list = []
    api = _api(li_api, sent)
    api._m01_ac_is_on = lambda: True
    api._send_command_via_rvc("remoteVehACSmartControl",
                              {"acCtrlType": "frtACSw", "acCtrlValue": "ON"},
                              poll=False, timeout=1)
    assert sent[0][0] == "remote_ac_ctrl_new"
