"""车窗 cover 的「车端 0…99 ↔ HA 0…100」刻度换算（2026-12-26 自检第 9 轮）。

★ 背景（用户视角）：
  `LiCarWindowCover` 的 docstring 一直写着「HA position 100 = 物理全开」，
  但两处取值都把车端的 99 原样透出：
    · 读侧 `current_cover_position = int(round(physical))`
    · 写侧 `_optimistic_pos = min(100, physical_posi)`
  ⇒ 车主把车窗全开，HA 上永远显示 **99%**；滑条停在差一格的位置，
  拖到 100 也只是重发一次 99，永远到不了「全开」那一格。
  而车端满开值是 App 里的 99（raw VSS 也停在 99）。

★ 本文件守的不变量：
  ① 车端 99/100 → HA 100；0 → 0；中间值四舍五入；无信号仍为 None
  ② 读侧（VSS = 99）报 100，且 is_closed 为 False
  ③ 写侧（open_cover / set_position(100)）乐观值也是 100，不是 99
  ④ set_position(60) 这类中间值不被换算影响（仍是 60，发 60）

★ 为什么用「真实执行」而不是读源码字符串：
  刻度换算是个边界 bug，字符里看不出对错 —— 必须把 cover.py 真正
  import 进来、造一个带 VSS 的 coordinator，断言属性与下发报文。
"""
from __future__ import annotations

import asyncio
import importlib.util
import sys
import types
from pathlib import Path

import pytest

_INTEG = (Path(__file__).resolve().parent.parent
          / "custom_components" / "lixiang_auto")


# ---------------------------------------------------------------------------
# 最小 homeassistant 桩（只需 import 期会被求值的东西）
# ---------------------------------------------------------------------------

def _install_ha_stubs() -> None:
    ha = types.ModuleType("homeassistant")
    sys.modules["homeassistant"] = ha

    def _sub(name: str, **attrs):
        m = types.ModuleType(name)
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

    class _CoverFeatures:
        OPEN = 1
        CLOSE = 2
        SET_POSITION = 4

        def __or__(self, other):
            return self

        def __ror__(self, other):
            return self

    _sub("homeassistant.core", HomeAssistant=_Base, callback=lambda f: f)
    _sub(
        "homeassistant.const",
        PERCENTAGE="%",
        UnitOfTemperature=types.SimpleNamespace(CELSIUS="CELSIUS"),
    )
    _sub("homeassistant.config_entries", ConfigEntry=_Base)
    _sub("homeassistant.exceptions", HomeAssistantError=Exception)
    _sub("homeassistant.helpers")
    _sub("homeassistant.helpers.device_registry", DeviceInfo=_Base,
         async_get=lambda *a, **k: None)
    _sub("homeassistant.helpers.entity_platform", AddEntitiesCallback=_Base)
    _sub("homeassistant.helpers.update_coordinator",
         CoordinatorEntity=_CoordinatorEntity, CoordinatorUpdateFailed=Exception)
    _sub("homeassistant.helpers.entity", Entity=_Entity)
    _sub("homeassistant.components.cover", CoverEntity=_Entity,
         CoverEntityFeature=_CoverFeatures())


def _load_cover():
    _install_ha_stubs()
    pkg = types.ModuleType("lixiang_auto")
    pkg.__path__ = [str(_INTEG)]
    sys.modules["lixiang_auto"] = pkg

    cover = importlib.util.spec_from_file_location(
        "lixiang_auto.cover", _INTEG / "cover.py")
    mod = importlib.util.module_from_spec(cover)
    sys.modules["lixiang_auto.cover"] = mod
    cover.loader.exec_module(mod)
    # 测试里放行控制门禁（HA 运行时才需要）
    mod.require_control = lambda f: f
    return mod


class _FakeHass:
    async def async_add_executor_job(self, fn, *a):
        return fn(*a)


class _FakeCoordinator:
    def __init__(self, vss=None):
        self.data = {"vss": vss or {}}
        self.refreshed = 0

    async def async_request_refresh(self):
        self.refreshed += 1


class _FakeApi:
    """记录下发报文；成功返回带 pushState 的结果。"""

    mesh_enabled = False

    def __init__(self):
        self.calls: list[tuple[str, dict]] = []

    def send_command(self, cmd_key, cmd_data):
        self.calls.append((cmd_key, cmd_data))
        return {"pushState": 5, "resultCode": 0}


@pytest.fixture(scope="module")
def cover():
    return _load_cover()


def _make(cover, vss=None):
    coord = _FakeCoordinator(vss)
    api = _FakeApi()
    ent = cover.LiCarWindowCover(coord, api, None, "TESTVIN1234567890")
    ent.hass = _FakeHass()
    return ent, api, coord


# ---------------------------------------------------------------------------
# ① 纯换算函数
# ---------------------------------------------------------------------------

@pytest.mark.parametrize("physical,expected", [
    (99, 100),      # 车端满开 → HA 全开
    (100, 100),     # 越界/防御：也折成 100
    (98, 98),       # 差一格的物理值就是真的 98%
    (0, 0),
    (60, 60),
    (59.6, 60),     # 四舍五入
    (None, None),
])
def test_ha_window_position(cover, physical, expected):
    assert cover.ha_window_position(physical) == expected


# ---------------------------------------------------------------------------
# ② 读侧：VSS 原始 99 必须显示 100
# ---------------------------------------------------------------------------

def test_full_open_reads_as_100(cover):
    ent, _, _ = _make(cover, {"window_main": {"value": 99},
                              "window_copilot": {"value": 99},
                              "window_back_left": {"value": 99},
                              "window_back_right": {"value": 99}})
    assert ent.current_cover_position == 100
    assert ent.physical_open_percent == 100
    assert ent.is_closed is False


def test_mid_position_reads_as_is(cover):
    ent, _, _ = _make(cover, {"window_main": {"value": 60},
                              "window_copilot": {"value": 0},
                              "window_back_left": {"value": 0},
                              "window_back_right": {"value": 0}})
    assert ent.current_cover_position == 60
    # 逐窗原始值仍按车端刻度给（99 才代表满开）
    assert ent.extra_state_attributes["window_positions"]["window_main"] == 60


def test_closed_reads_as_zero(cover):
    ent, _, _ = _make(cover, {"window_main": {"value": 0},
                              "window_copilot": {"value": 0},
                              "window_back_left": {"value": 0},
                              "window_back_right": {"value": 0}})
    assert ent.current_cover_position == 0
    assert ent.is_closed is True


def test_no_signal_stays_unknown(cover):
    ent, _, _ = _make(cover, {})
    assert ent.current_cover_position is None
    assert ent.is_closed is None


# ---------------------------------------------------------------------------
# ③④ 写侧：乐观值同刻度，下发值仍是车端的 99
# ---------------------------------------------------------------------------

def test_open_cover_sends_99_and_shows_100(cover):
    ent, api, coord = _make(cover, {})
    asyncio.run(ent.async_open_cover())
    key, data = api.calls[-1]
    assert key == "remoteVehWdwControl"
    assert set(data.values()) == {"99"}, "全开必须下发车端满开值 99"
    assert ent.current_cover_position == 100, "乐观值也应显示 100，不是 99"
    assert coord.refreshed == 1


def test_set_position_100_sends_99_and_shows_100(cover):
    ent, api, _ = _make(cover, {})
    asyncio.run(ent.async_set_cover_position(position=100))
    _key, data = api.calls[-1]
    assert set(data.values()) == {"99"}
    assert ent.current_cover_position == 100


def test_set_position_mid_is_untouched(cover):
    ent, api, _ = _make(cover, {})
    asyncio.run(ent.async_set_cover_position(position=60))
    _key, data = api.calls[-1]
    assert set(data.values()) == {"60"}
    assert ent.current_cover_position == 60
