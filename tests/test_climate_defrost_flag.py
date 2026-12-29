"""`defrost` 诊断属性不得「非空即真」（自检第 32 轮）.

`LiCarClimate.extra_state_attributes` 原写法：

    defrost = self._sig(KEY_DEFROST)
    if defrost is not None:
        attrs["defrost"] = bool(defrost)

服务端把车端数值当字符串回来（`_ac_running` 因此要 `int(float(val))`），
而 `bool("0")` / `bool("0.0")` / `bool("false")` 全是 True
→ 除霜关闭时属性仍报「除霜中」。

口径：走与 `binary_sensor.is_on` 同一张归一表（`flag_values`）；
认不出的值（中文状态串等）不写该属性，不猜。
"""
from __future__ import annotations

import importlib.util
import sys
import types
from pathlib import Path
from unittest.mock import MagicMock

import pytest

_INTEG = Path(__file__).resolve().parent.parent / "custom_components" / "lixiang_auto"


def _load_flag_values():
    name = "lixiang_auto_flag_values_under_test"
    spec = importlib.util.spec_from_file_location(name, _INTEG / "flag_values.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def _stub_ha():
    ha = types.ModuleType("homeassistant")
    ha.__path__ = []
    sys.modules["homeassistant"] = ha

    def _sub(name, **attrs):
        m = types.ModuleType(name)
        for k, v in attrs.items():
            setattr(m, k, v)
        sys.modules[name] = m
        return m

    _sub("homeassistant.exceptions", HomeAssistantError=Exception)

    class _Base:
        def __init__(self, *a, **k):
            pass

    hvac = types.SimpleNamespace(OFF="off", COOL="cool", HEAT="heat", AUTO="auto")
    feat = types.SimpleNamespace(TARGET_TEMPERATURE=1, TURN_ON=8, TURN_OFF=16)
    _sub("homeassistant.components")
    _sub("homeassistant.components.climate", ClimateEntity=_Base,
         ClimateEntityFeature=feat, HVACMode=hvac)
    _sub("homeassistant.config_entries", ConfigEntry=_Base)
    _sub("homeassistant.const", ATTR_TEMPERATURE="temperature",
         UnitOfTemperature=types.SimpleNamespace(CELSIUS="°C"))
    _sub("homeassistant.core", HomeAssistant=_Base, callback=lambda f: f)
    _sub("homeassistant.helpers")
    _sub("homeassistant.helpers.device_registry", DeviceInfo=dict)
    _sub("homeassistant.helpers.entity_platform", AddEntitiesCallback=_Base)

    class _CoordEntity:          # 与 ClimateEntity 必须是不同的类对象
        def __init__(self, *a, **k):
            pass

    _sub("homeassistant.helpers.update_coordinator", CoordinatorEntity=_CoordEntity)



def _load_climate():
    _stub_ha()
    pkg = types.ModuleType("lixiang_auto")
    pkg.__path__ = [str(_INTEG)]
    sys.modules.setdefault("lixiang_auto", pkg)
    for name in ("li_api", "const", "gate", "entity_helper", "device", "flag_values"):
        full = f"lixiang_auto.{name}"
        if full in sys.modules:
            continue
        spec = importlib.util.spec_from_file_location(full, _INTEG / (name + ".py"))
        mod = importlib.util.module_from_spec(spec)
        sys.modules[full] = mod
        spec.loader.exec_module(mod)
    spec = importlib.util.spec_from_file_location(
        "lixiang_auto.climate", _INTEG / "climate.py")
    mod = importlib.util.module_from_spec(spec)
    sys.modules["lixiang_auto.climate"] = mod
    spec.loader.exec_module(mod)
    return mod


@pytest.fixture(scope="module")
def flag_values():
    return _load_flag_values()


@pytest.fixture(scope="module")
def climate():
    return _load_climate()


def _entity(climate, **signals):
    ent = object.__new__(climate.LiCarClimate)
    ent.coordinator = types.SimpleNamespace(
        data={"vss": {k: {"value": v} for k, v in signals.items()}},
        last_update_success=True,
        async_request_refresh=MagicMock(),
    )
    ent._last_result = None
    return ent


# ---------------------------------------------------------------------------
# ① 归一表本身
# ---------------------------------------------------------------------------

@pytest.mark.parametrize("raw,expected", [
    (True, True), (False, False),
    (1, True), (0, False),
    ("1", True), ("0", False),
    (" 1 ", True), ("0.0", False), ("2.0", True),
    ("ON", True), ("off", False), ("false", False), ("", False),
    ("TRUE", True),
])
def test_as_flag_table(flag_values, raw, expected):
    assert flag_values.as_flag(raw) is expected


@pytest.mark.parametrize("raw", [None, "脏", "未知", float("nan"), object()])
def test_as_flag_unparsable_is_none(flag_values, raw):
    assert flag_values.as_flag(raw) is None


def test_flag_number_independence(flag_values):
    """整数版仍保留（binary_sensor 用它的 0/1/2 分级语义）。"""
    assert flag_values.coerce_flag_number("2") == 2
    assert flag_values.coerce_flag_number("0.0") == 0
    assert flag_values.coerce_flag_number("脏") is None


# ---------------------------------------------------------------------------
# ② 属性行为（改前必红：以下 "0"/"off"/"false" 三例都会报 True）
# ---------------------------------------------------------------------------

@pytest.mark.parametrize("raw,expected", [
    (0, False), ("0", False), ("0.0", False), ("off", False), ("false", False),
    (1, True), ("1", True), ("ON", True),
])
def test_defrost_attribute(climate, raw, expected):
    ent = _entity(climate, **{climate.KEY_DEFROST: raw})
    assert ent.extra_state_attributes["defrost"] is expected


def test_defrost_absent_when_unparsable(climate):
    """认不出的值 → 不写属性（而不是凭非空字符串猜「除霜中」）。"""
    ent = _entity(climate, **{climate.KEY_DEFROST: "未知状态"})
    assert "defrost" not in ent.extra_state_attributes


def test_defrost_absent_when_signal_missing(climate):
    ent = _entity(climate)
    assert "defrost" not in ent.extra_state_attributes


def test_other_attributes_intact(climate):
    ent = _entity(climate, **{climate.KEY_DEFROST: "1",
                              climate.KEY_FAN_SPEED: "2"})
    attrs = ent.extra_state_attributes
    assert attrs["defrost"] is True
    assert attrs["fan_speed"] == "2"
    assert attrs["countdown_minutes"] == climate.AC_COUNTDOWN
    assert attrs["ac_ctrl_type"] == climate.AC_TYPE_FRONT


# ---------------------------------------------------------------------------
# ③ 源码守卫：不得再回到 bool(true) / 单份实现
# ---------------------------------------------------------------------------

def test_source_no_bool_defrost(climate):
    src = (_INTEG / "climate.py").read_text(encoding="utf-8")
    assert "bool(defrost)" not in src, "defrost 不得再用 bool() 猜真值"
    block = src.split('defrost = self._sig(KEY_DEFROST)', 1)[1]
    assert "as_flag(defrost)" in block.split("fan = self._sig", 1)[0]


def test_source_single_implementation(climate):
    """归一表只有 flag_values 一份；binary_sensor 通过导入复用。"""
    bs = (_INTEG / "binary_sensor.py").read_text(encoding="utf-8")
    assert "from .flag_values import coerce_flag_number" in bs
    assert "def coerce_flag_number(" not in bs, "binary_sensor 不得再自带一份实现"
    fv = (_INTEG / "flag_values.py").read_text(encoding="utf-8")
    assert "def coerce_flag_number(" in fv
    assert "def as_flag(" in fv
