"""声明表里的枚举名大小写不敏感（2026-12-26 自检第 12 轮）。

事故形态（**静默失败**）
------------------------
`signals.py` 是 `tools/gen_signals.py` 机械生成的表，历史条目里混着
`state_class="total_increasing"` / `"measurement"` / `"total"` 这类**小写**写法
（12 条），而 `sensor._SCLASS` 的键是大写枚举名、查表是精确匹配：

    if spec.state_class and spec.state_class in _SCLASS:   # ← 小写永远不命中

⇒ 这 12 条声明被**静默丢弃**：实体没有 `state_class`，HA 不给它建长时统计，
   能源面板/历史曲线里查不到，而作者看表以为已经声明好了（比报错更难发现）。

受影响实体（都是用户会在能耗页/统计里看的）：今日里程、今日电耗、今日油耗、
本月油耗、本月节省、本月平均电耗/油耗、实时告警数、保养到期项、
陪伴天数、陪伴里程、耗电行驶。

修复
----
`sensor.enum_key / enum_get / unit_of`：查表前先归一（去空白+大写），
单位不认识就**原样透传**（两套描述来源统一到同一规则）。
仍只认表里已有的值 —— 拼错的枚举名照旧忽略，不把垃圾塞给 HA。

★ 顺带的反向守护：所有**声明了解析不出**的 state_class 名必须报出来，
  避免以后又出现「表里写了、实体上没有」的静默丢弃。
"""
from __future__ import annotations

import importlib.util
import sys
import types
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
INTEG = ROOT / "custom_components" / "lixiang_auto"

#: 已知用小写写法声明、修复前被丢弃的 key（回归锚点）
LOWERCASE_KEYS = (
    "veh_alarm_count", "maint_expire_count",
    "today_mileage", "today_elec_energy", "today_fuel_consumption",
    "month_fuel_energy", "month_save_money",
    "month_avg_elec_energy", "month_avg_fuel_energy",
    "stat_days", "stat_mileage", "stat_elec_mileage",
)


# ---------------------------------------------------------------------------
# 最小 homeassistant 桩（只为让 sensor.py / signals.py 能 import）
# -----------------------------------------------------------------------------
class _Meta(type):
    """枚举桩：`SensorStateClass.MEASUREMENT` → 一个稳定可比较的字符串。"""

    def __getattr__(cls, name):
        if name.startswith("_"):
            raise AttributeError(name)
        return f"{cls.__name__}.{name}"


class _Base:
    def __init__(self, *a, **k):
        pass

    def async_write_ha_state(self):
        pass


class _CoordinatorEntity(_Base):
    def __init__(self, coordinator=None, *a, **k):
        super().__init__(*a, **k)
        self.coordinator = coordinator

    @property
    def available(self):
        return True


class _SensorEntity(_Base):
    _attr_has_entity_name = True


class _RestoreSensor(_SensorEntity):
    pass


class _Desc:
    def __init__(self, **kw):
        for k, v in kw.items():
            setattr(self, k, v)


def _install_stubs() -> None:
    ha = types.ModuleType("homeassistant")
    sys.modules["homeassistant"] = ha

    def _sub(name: str, **attrs):
        m = types.ModuleType(name)
        for k, v in attrs.items():
            setattr(m, k, v)
        sys.modules[name] = m
        return m

    class _DeviceInfo(dict):
        def __init__(self, **kw):
            super().__init__(**kw)

    _sub("homeassistant.core", HomeAssistant=_Base, callback=lambda f: f)
    _sub(
        "homeassistant.const",
        STATE_UNKNOWN="unknown",
        PERCENTAGE="%",
        UnitOfTemperature=type("UnitOfTemperature", (object,), {"__class_getitem__": None}),
        UnitOfPressure=type("UnitOfPressure", (object,), {}),
        UnitOfLength=type("UnitOfLength", (object,), {}),
        UnitOfSpeed=type("UnitOfSpeed", (object,), {}),
        UnitOfPower=type("UnitOfPower", (object,), {}),
        UnitOfElectricPotential=type("UnitOfElectricPotential", (object,), {}),
        UnitOfElectricCurrent=type("UnitOfElectricCurrent", (object,), {}),
        UnitOfTime=type("UnitOfTime", (object,), {}),
        EntityCategory=_Meta("EntityCategory", (object,), {}),
    )
    _sub("homeassistant.config_entries", ConfigEntry=_Base)
    _sub("homeassistant.exceptions", HomeAssistantError=Exception)
    helpers = _sub("homeassistant.helpers")
    _sub("homeassistant.helpers.entity_platform", AddEntitiesCallback=_Base)
    _sub("homeassistant.helpers.update_coordinator", CoordinatorEntity=_CoordinatorEntity)
    _sub("homeassistant.helpers.entity", Entity=_Base)
    dr = _sub(
        "homeassistant.helpers.device_registry",
        DeviceInfo=_DeviceInfo,
        async_get=lambda *a, **k: None,
    )
    helpers.device_registry = dr
    _sub(
        "homeassistant.components.sensor",
        RestoreSensor=_RestoreSensor,
        SensorEntity=_SensorEntity,
        SensorEntityDescription=_Desc,
        SensorDeviceClass=_Meta("SensorDeviceClass", (object,), {}),
        SensorStateClass=_Meta("SensorStateClass", (object,), {}),
    )
    # homeassistant.const 里的单位常量按枚举名给出稳定值
    const = sys.modules["homeassistant.const"]
    for cls_name in ("UnitOfTemperature", "UnitOfPressure", "UnitOfLength",
                     "UnitOfSpeed", "UnitOfPower", "UnitOfElectricPotential",
                     "UnitOfElectricCurrent", "UnitOfTime"):
        setattr(const, cls_name, _Meta(cls_name, (object,), {}))


def _package() -> types.ModuleType:
    """注册 lixiang_auto 包 + 三个只被 sensor.py 取几个符号的假子模块。"""
    pkg = types.ModuleType("lixiang_auto")
    pkg.__path__ = [str(INTEG)]
    sys.modules["lixiang_auto"] = pkg
    const = types.ModuleType("lixiang_auto.const")
    const.CONF_VIN = "vin"
    const.DOMAIN = "lixiang_auto"
    const.LOGGER_NAME = "lixiang_auto"
    sys.modules["lixiang_auto.const"] = const
    eh = types.ModuleType("lixiang_auto.entity_helper")
    eh.route_id_of_vin = lambda vin: str(vin)
    sys.modules["lixiang_auto.entity_helper"] = eh
    dev = types.ModuleType("lixiang_auto.device")
    dev.build_device_info = lambda *a, **k: {}
    sys.modules["lixiang_auto.device"] = dev
    return pkg


def _load(name: str):
    spec = importlib.util.spec_from_file_location(
        f"lixiang_auto.{name}", INTEG / f"{name}.py")
    mod = importlib.util.module_from_spec(spec)
    sys.modules[f"lixiang_auto.{name}"] = mod
    spec.loader.exec_module(mod)
    return mod


@pytest.fixture(scope="module")
def mods():
    saved = dict(sys.modules)
    _install_stubs()
    _package()
    sensor = _load("sensor")
    # signals 需要 sensor 的三张表 + 助手（相对 import 靠 sys.modules 解析）
    signals = _load("signals")
    yield {"sensor": sensor, "signals": signals}
    # ★ 必须复原：本文件的 `lixiang_auto.const` 只是几个符号的假模块，
    #   漏给后面的模块会让 coordinator 的 `from .const import ...` 直接 ImportError
    #   （2026-12-26 实测：test_owner_cache_negative / test_time_charge_route /
    #    test_sentinel_videos 全篇报错）。
    for name in [n for n in sys.modules if n.startswith(("homeassistant", "lixiang_auto"))]:
        if name in saved:
            sys.modules[name] = saved[name]
        else:
            sys.modules.pop(name, None)


# ---------------------------------------------------------------------------


class TestHelpers:
    def test_enum_key_normalizes(self, mods):
        s = mods["sensor"]
        assert s.enum_key(" total_increasing ") == "TOTAL_INCREASING"
        assert s.enum_key(None) == ""
        assert s.enum_key("Measurement") == "MEASUREMENT"

    def test_enum_get_resolves_lowercase(self, mods):
        s = mods["sensor"]
        assert s.enum_get(s._SCLASS, "total") is s._SCLASS["TOTAL"]
        assert s.enum_get(s._SCLASS, "measurement") is s._SCLASS["MEASUREMENT"]
        assert s.enum_get(s._SCLASS, "") is None
        assert s.enum_get(s._SCLASS, None) is None

    def test_enum_get_does_not_invent_values(self, mods):
        """拼错的枚举名不得硬塞给 HA（宁缺勿错）。"""
        s = mods["sensor"]
        assert s.enum_get(s._SCLASS, "totally_bogus") is None
        assert s.enum_get(s._DCLASS, "not_a_class") is None

    def test_unit_of_passes_unknown_through(self, mods):
        """未知单位原样透传（km/hr 是充电效率的官方单位）。"""
        s = mods["sensor"]
        assert s.unit_of("km/hr") == "km/hr"          # 不在表里 → 原样
        assert s.unit_of("km") == s._UNITS["km"]      # 在表里 → 换成 HA 常量
        assert s.unit_of(None) is None
        assert s.unit_of("") is None


class TestLegacyTable:
    """手写表 SENSOR_DESCRIPTIONS 走 _mk()。"""

    def test_mk_lowercase_state_class(self, mods):
        s = mods["sensor"]
        d = s._mk("x", ("名称", "DISTANCE", "km", "measurement", "mdi:x", None))
        assert getattr(d, "state_class", None) is s._SCLASS["MEASUREMENT"]

    def test_mk_lowercase_device_class(self, mods):
        s = mods["sensor"]
        d = s._mk("y", ("名称", "distance", "km", None, "mdi:x", None))
        assert getattr(d, "device_class", None) is s._DCLASS["DISTANCE"]

    def test_mk_unknown_unit_not_dropped(self, mods):
        s = mods["sensor"]
        d = s._mk("z", ("名称", None, "km/hr", None, "mdi:x", None))
        assert getattr(d, "native_unit_of_measurement", None) == "km/hr"


class TestSignalsTable:
    """自动生成表 signals.SIGNALS 走 to_sensor_description()。"""

    def test_lowercase_declarations_now_effective(self, mods):
        sg = mods["signals"]
        for key in LOWERCASE_KEYS:
            spec = sg.SIGNALS[key]
            assert spec.state_class, f"{key}: 前提变了（已改成大写写法）"
            d = sg.to_sensor_description(spec)
            assert getattr(d, "state_class", None) is not None, (
                f"{key}: state_class={spec.state_class!r} 被静默丢弃 —— "
                "实体没有 state_class，长时统计不会生成")

    def test_declared_state_class_never_silently_dropped(self, mods):
        """全表守护：凡是声明了 state_class 的 sensor，描述里都必须有。"""
        sg = mods["signals"]
        dropped = [
            s.key for s in sg.SIGNALS.values()
            if "sensor" in s.platforms and s.state_class
            and getattr(sg.to_sensor_description(s), "state_class", None) is None
        ]
        assert not dropped, f"这些 sensor 的 state_class 解析不出：{dropped}"

    def test_mass_drop_guard_count(self, mods):
        """计数锚点：声明了 state_class 的 sensor 至少 40 条（修复前只有 35 生效）。"""
        sg = mods["signals"]
        eff = [
            s for s in sg.SIGNALS.values()
            if "sensor" in s.platforms and s.state_class
            and getattr(sg.to_sensor_description(s), "state_class", None) is not None
        ]
        assert len(eff) >= 40, f"生效的 state_class 只有 {len(eff)} 条，疑似又被静默丢弃"

    def test_unknown_unit_kept_on_signal_path(self, mods):
        sg = mods["signals"]
        spec = sg.SIGNALS["charge_power_cltc"]
        d = sg.to_sensor_description(spec)
        assert getattr(d, "native_unit_of_measurement", None) == "km/hr"


class TestSourceGuard:
    """源码级：两处都不许再写成精确匹配。"""

    def test_no_exact_match_lookup(self, mods):
        import re

        for name in ("sensor", "signals"):
            src = (INTEG / f"{name}.py").read_text(encoding="utf-8")
            # \b 界定：避免误命中 binary_sensor 的 _DCLASS_BS
            assert not re.search(r"\bin _SCLASS\b", src), \
                f"{name}.py 又写成精确匹配 state_class（小写声明会被静默丢弃）"
            assert not re.search(r"\bin _DCLASS\b", src), \
                f"{name}.py 又写成精确匹配 device_class"
        assert "enum_get(_SCLASS" in (INTEG / "sensor.py").read_text(encoding="utf-8")
        assert "enum_get(_SCLASS" in (INTEG / "signals.py").read_text(encoding="utf-8")
