"""M 系（理想 ONE）不许在 HA 里改「充电模式」（自检第 20 轮）。

背景
----
`select.LiCarChargingModeSelect` 写的是 ``remote_charge_control`` + 一整套
X 系报文（``OrderChargingMode`` / ``reserveStartTime`` / ``isContinue`` …）。
但在 M 系上这条 cmdKey 会被 ``li_api._M01_CMDKEY_MAP`` 折叠成
**「开始充电」**（``remote_charging_start``），而该键不在
``_M01_CMDDATA_KEYS`` 白名单里 ⇒ 整段 cmdData 被丢弃。

⇒ 车主只想把「按时开始」换成「低价充电」，**车会立刻开始充电**，
   模式一点没改；UI 还因为乐观更新显示新模式。
这和第 10 轮 time.py 修的是同一处通道分流边界，只是 select 一直漏着。

不变量
------
① M 系（``_use_send_command_channel()`` 为真）→ **一条命令都不许发**，
   抛 ``LiCommandError(submitted=False)``，文案要说出「会变成开始充电」。
② X 系行为不变：报文照发，``OrderChargingMode`` / 低价充电联动关保温不受影响。
③ api 上没有 ``_use_send_command_channel``（老桩/改名）→ 按非 M 系处理，不误伤。
"""

from __future__ import annotations

import asyncio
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

    class _CoordinatorEntity:
        def __init__(self, coordinator=None, *a, **k):
            self.coordinator = coordinator

        @property
        def available(self):
            return True

    class _Entity:
        _attr_has_entity_name = False

        def async_write_ha_state(self):
            pass

    _sub("homeassistant.core", HomeAssistant=_Base, callback=lambda f: f)
    _sub("homeassistant.const", PERCENTAGE="%",
         UnitOfTemperature=types.SimpleNamespace(CELSIUS="CELSIUS"))
    _sub("homeassistant.config_entries", ConfigEntry=_Base)
    _sub("homeassistant.exceptions", HomeAssistantError=Exception)
    for extra in ("homeassistant.helpers", "homeassistant.util", "homeassistant.util.dt"):
        _sub(extra)
    _sub("homeassistant.helpers.device_registry", DeviceInfo=_Base,
         async_get=lambda *a, **k: None)
    _sub("homeassistant.helpers.entity_platform", AddEntitiesCallback=_Base)
    _sub("homeassistant.helpers.update_coordinator",
         CoordinatorEntity=_CoordinatorEntity, CoordinatorUpdateFailed=Exception)
    _sub("homeassistant.helpers.entity", Entity=_Entity)
    _sub("homeassistant.components.select", SelectEntity=_Entity)
    _sub("homeassistant.components.switch", SwitchEntity=_Entity)
    _sub("homeassistant.components.number", NumberEntity=_Entity,
         NumberDeviceClass=types.SimpleNamespace(TEMPERATURE="TEMPERATURE"),
         NumberMode=types.SimpleNamespace(BOX="BOX"))
    _sub("homeassistant.components.time", TimeEntity=_Entity)
    _sub("homeassistant.components.sensor", SensorEntity=_Entity,
         SensorDeviceClass=types.SimpleNamespace(), SensorStateClass=types.SimpleNamespace())


def _load(mod_name: str):
    spec = importlib.util.spec_from_file_location(
        f"lixiang_auto.{mod_name}", _INTEG / f"{mod_name}.py")
    mod = importlib.util.module_from_spec(spec)
    sys.modules[f"lixiang_auto.{mod_name}"] = mod
    spec.loader.exec_module(mod)
    return mod


@pytest.fixture(scope="module")
def mods():
    _install_ha_stubs()
    pkg = types.ModuleType("lixiang_auto")
    pkg.__path__ = [str(_INTEG)]
    sys.modules["lixiang_auto"] = pkg

    li_api = _load("li_api")
    gate = _load("gate")
    gate.require_control = lambda f: f

    out = {"li_api": li_api}
    select = _load("select")
    if hasattr(select, "require_control"):
        select.require_control = lambda f: f
    out["select"] = select
    return out


class _FakeHass:
    async def async_add_executor_job(self, fn, *a):
        return fn(*a)


class _FakeCoordinator:
    def __init__(self, vss=None):
        self.data = {"vss": vss or {}}

    async def async_request_refresh(self):
        pass


class _ApiRecording:
    """记录掉用的 send_command；不发网络。"""

    def __init__(self, *, m01: bool | None):
        self.mesh_enabled = False
        self.calls: list[tuple[str, dict]] = []
        if m01 is not None:
            self._is_m01_flag = m01

    def _use_send_command_channel(self) -> bool:
        return bool(self._is_m01_flag)

    def send_command(self, key, data=None, **kw):
        self.calls.append((key, dict(data or {})))
        return {"ok": True, "pushState": 5, "resultCode": 0}


class _ApiNoProbe:
    """没有 _use_send_command_channel 的老桩（判据缺失）。"""

    def __init__(self):
        self.mesh_enabled = False
        self.calls: list[tuple[str, dict]] = []

    def send_command(self, key, data=None, **kw):
        self.calls.append((key, dict(data or {})))
        return {"ok": True, "pushState": 5, "resultCode": 0}


VIN = "TESTVIN0000000000"


def _make(mods, api, vss=None):
    ent = mods["select"].LiCarChargingModeSelect(
        _FakeCoordinator(vss), api, None, VIN)
    ent.hass = _FakeHass()
    return ent


def _run(coro):
    return asyncio.new_event_loop().run_until_complete(coro)


# ------------------------------------------------------------------ M 系拒绝


def test_m01_refuses_without_sending(mods):
    api = _ApiRecording(m01=True)
    ent = _make(mods, api)
    with pytest.raises(mods["li_api"].LiCommandError) as ei:
        _run(ent.async_select_option("低价充电"))
    err = ei.value
    assert err.submitted is False, "一条都没发，重试是安全的"
    assert api.calls == [], "M 系绝不能把 remote_charge_control 发出去（会被当成开始充电）"
    assert "开始充电" in str(err)
    assert "理想 App" in str(err)


def test_m01_refuses_for_every_mode(mods):
    api = _ApiRecording(m01=True)
    ent = _make(mods, api)
    for option in ("按时开始", "按时结束", "低价充电"):
        with pytest.raises(mods["li_api"].LiCommandError):
            _run(ent.async_select_option(option))
    assert api.calls == []


def test_m01_unknown_option_still_warns_only(mods):
    api = _ApiRecording(m01=True)
    ent = _make(mods, api)
    _run(ent.async_select_option("不存在"))
    assert api.calls == []


# ------------------------------------------------------------ X 系行为不变


def test_x_series_still_sends_mode(mods):
    api = _ApiRecording(m01=False)
    ent = _make(mods, api, {
        "scheduled_charge_start": {"value": "22:30"},
        "scheduled_charge_end": {"value": "06:30"},
        "charge_order_mode": {"value": 0},
        "scheduled_charge_switch": {"value": 1},
    })
    _run(ent.async_select_option("低价充电"))
    assert len(api.calls) == 1
    key, data = api.calls[0]
    assert key == "remote_charge_control"
    assert data["OrderChargingMode"] == "2"
    assert data["reserveStartTime"] == "22:30"
    assert data["NewReserveFinishTime"] == "06:30"
    assert data["batteryInsulation"] == "0", "低价充电仍要联动关闭电池保温"


def test_api_without_probe_is_not_treated_as_m01(mods):
    api = _ApiNoProbe()
    ent = _make(mods, api)
    _run(ent.async_select_option("按时开始"))
    assert len(api.calls) == 1, "判据缺失时不能误伤 X 系"


def test_is_m01_helper_is_fail_safe(mods):
    class _Boom(_ApiRecording):
        def _use_send_command_channel(self):
            raise RuntimeError("boom")

    api = _Boom(m01=True)
    ent = _make(mods, api)
    assert ent._is_m01() is False, "判据异常时按非 M 系处理（不误伤）"
