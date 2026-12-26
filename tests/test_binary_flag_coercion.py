"""二元传感器状态判定的取值归一（2026-12-26 自检第 14 轮）。

★ 背景（用户视角）：
  `LiCarBinarySensor.is_on` 原先这样把 VSS 原始值转成整数：

      try:
          n = int(val)
      except (TypeError, ValueError):
          try:
              return bool(val)      # ← 任何非空字符串都是真
          except Exception:
              return None

  于是只要服务端把数值当字符串回来、且形态不是纯整数（"0.0" 这种小数串），
  或者布尔量以 "false"/"off" 回来，判定就落到 `bool(val)`：
     · 未插枪 "0.0"  → 已插入
     · 已落锁 "0.0"  → 未落锁
     · 哨兵开关 "false" → 开启
  这是 2026-10-11 那批「未插枪却显示已插」误报的同一类假阳（当时只修了
  PLUGGED 的 ==2/==1 规则，没动取值归一这一层）。

  另外尾门聚合分支写成了

      return n != 0 if n in (0, 1) else (n == 1)

  两个分支恒等（n ∈ {0,1} 时 `n != 0` 就等价于 `n == 1`），整句塌缩成
  `n == 1`，与紧邻的 App 规则（`(v == 2 || v == 0 || v == 3) ? 0 : 1`）
  不一致 —— 注释说的「其它值算开」并没有实现。

★ 本文件守的不变量：
  ① 归一表语义：布尔/整数/浮点/数字串/小数串/真值词 → 整数；认不出 → None
  ② 认不出时实体显示 unknown，而不是「非空即真」猜个开启
  ③ 各语义分支的判定不被这次改动波及（lock/door/plug/lid/json）
  ④ 尾门聚合与 App 规则一致：0/2/3 关，其余开；锁信号在时锁优先
"""
from __future__ import annotations

import importlib.util
import sys
import types
from pathlib import Path

import pytest

_INTEG = (Path(__file__).resolve().parent.parent
          / "custom_components" / "lixiang_auto")


def _install_ha_stubs() -> None:
    ha = types.ModuleType("homeassistant")
    sys.modules["homeassistant"] = ha

    def _mod(name: str, **attrs):
        m = types.ModuleType(name)
        for k, v in attrs.items():
            setattr(m, k, v)
        sys.modules[name] = m
        return m

    class _Base:
        def __init__(self, *a, **k):
            for key, value in k.items():
                setattr(self, key, value)

    class _CoordinatorEntity:
        def __init__(self, coordinator=None, *a, **k):
            self.coordinator = coordinator

    class _Enum:
        def __init__(self, *a):
            pass

    class _BinarySensorEntity:
        """与 CoordinatorEntity 必须是不同的类（同体会 duplicate base class）。"""
        _attr_has_entity_name = False
        _attr_is_on = None

        def async_write_ha_state(self):
            pass

    _mod("homeassistant.core", HomeAssistant=_Base, callback=lambda f: f)
    _mod("homeassistant.const", PERCENTAGE="%",
         EntityCategory=types.SimpleNamespace(DIAGNOSTIC="diagnostic"))
    _mod("homeassistant.exceptions", HomeAssistantError=Exception)
    _mod("homeassistant.config_entries", ConfigEntry=_Base)
    for extra in ("homeassistant.helpers", "homeassistant.util",
                  "homeassistant.util.dt", "homeassistant.components"):
        _mod(extra).__path__ = []
    _mod("homeassistant.helpers.entity_platform", AddEntitiesCallback=_Base)
    _mod("homeassistant.helpers.update_coordinator",
         CoordinatorEntity=_CoordinatorEntity, CoordinatorUpdateFailed=Exception)
    _mod("homeassistant.helpers.device_registry", DeviceInfo=dict,
         async_get=lambda *a, **k: None)
    _mod("homeassistant.components.binary_sensor",
         BinarySensorEntity=_BinarySensorEntity,
         BinarySensorEntityDescription=_Base,
         BinarySensorDeviceClass=types.SimpleNamespace(
             LOCK="lock", DOOR="door", PLUG="plug", CONNECTIVITY="connectivity",
             PROBLEM="problem", MOTION="motion", WINDOW="window",
             OPENING="opening", BATTERY_CHARGING="battery_charging",
             RUNNING="running", SAFETY="safety", SOUND="sound",
             VIBRATION="vibration"))


def _load(name: str):
    spec = importlib.util.spec_from_file_location(
        f"lixiang_auto.{name}", _INTEG / f"{name}.py")
    mod = importlib.util.module_from_spec(spec)
    sys.modules[f"lixiang_auto.{name}"] = mod
    spec.loader.exec_module(mod)
    return mod


@pytest.fixture(scope="module")
def mods():
    saved = dict(sys.modules)
    _install_ha_stubs()
    pkg = types.ModuleType("lixiang_auto")
    pkg.__path__ = [str(_INTEG)]
    sys.modules["lixiang_auto"] = pkg
    out = {"const": _load("const"), "signals": _load("signals"),
           "entity_helper": _load("entity_helper"),
           "binary_sensor": _load("binary_sensor")}
    yield out
    # 复原 sys.modules（第 12 轮的坑：桩模块留给后面的测试会打断 import）
    for key in list(sys.modules):
        if key.startswith("homeassistant") or key.startswith("lixiang_auto"):
            if key in saved:
                sys.modules[key] = saved[key]
            else:
                del sys.modules[key]


def _flag(mods, key: str, value, extra_vss: dict | None = None) -> bool | None:
    signals = mods["signals"]
    spec = signals.SIGNALS[key]
    desc = signals.to_binary_description(spec)
    vss = {key: {"value": value}}
    vss.update(extra_vss or {})
    coord = types.SimpleNamespace(data={"vss": vss})
    ent = mods["binary_sensor"].LiCarBinarySensor(
        coord, desc, spec, "TESTVIN0000000001")
    return ent.is_on


# ---------------------------------------------------------------------------
# ① 归一表
# ---------------------------------------------------------------------------

@pytest.mark.parametrize("raw,expected", [
    (True, 1), (False, 0),
    (2, 2), (0, 0), (-1, -1),
    (0.0, 0), (2.0, 2), (3.9, 3),
    ("2", 2), (" 1 ", 1), ("-1", -1),
    ("0.0", 0), ("2.0", 2), ("-1.0", -1),
    ("true", 1), ("TRUE", 1), ("On", 1), ("open", 1), ("opened", 1),
    ("false", 0), ("OFF", 0), ("no", 0), ("closed", 0), ("close", 0), ("", 0),
])
def test_coerce_accepts(mods, raw, expected):
    assert mods["binary_sensor"].coerce_flag_number(raw) == expected


@pytest.mark.parametrize("raw", [
    None, "未知", "已开启", "nan", float("nan"), float("inf"), [1], {"a": 1},
])
def test_coerce_unknown_is_none(mods, raw):
    assert mods["binary_sensor"].coerce_flag_number(raw) is None


# ---------------------------------------------------------------------------
# ② 小数串 / 布尔词不得再被读成「开」（旧实现会）
# ---------------------------------------------------------------------------

@pytest.mark.parametrize("value", ["0.0", "0", 0, 0.0, "false", "off"])
def test_lock_zero_forms_are_locked(mods, value):
    """已落锁：所有「0」形态都必须判 False。"""
    assert _flag(mods, "lock_main", value) is False


@pytest.mark.parametrize("value", ["0.0", "false"])
def test_door_zero_forms_are_closed(mods, value):
    assert _flag(mods, "door_main", value) is False


@pytest.mark.parametrize("value,expected", [
    ("2.0", True), ("2", True), (2, True),
    ("0.0", False), ("1.0", False), ("false", False),
])
def test_ac_gun_decimal_strings(mods, value, expected):
    assert _flag(mods, "charge_gun_ac", value) is expected


@pytest.mark.parametrize("value,expected", [
    ("1.0", True), ("0.0", False), ("2.0", False),
])
def test_dc_gun_decimal_strings(mods, value, expected):
    assert _flag(mods, "charge_gun_dc", value) is expected


def test_switch_word_false_is_off(mods):
    """SWITCH_ON 语义收字符串布尔词（"false" 不能再被 bool(str) 读成开启）。"""
    assert _flag(mods, "mirror_heat_left", "false") is False
    assert _flag(mods, "mirror_heat_left", "true") is True
    assert _flag(mods, "drv_seat_occupied", "0.0") is False


# ---------------------------------------------------------------------------
# ③ 认不出的值 → unknown（不猜）
# ---------------------------------------------------------------------------

def test_unknown_string_is_none(mods):
    assert _flag(mods, "lock_main", "未知") is None
    assert _flag(mods, "mirror_heat_right", "未知") is None


def test_charge_lid_sentinel_still_unknown(mods):
    """-1 是无效哨兵，不能被归一成「开」。"""
    assert _flag(mods, "charge_port_lid", "-1") is None
    assert _flag(mods, "charge_port_lid", "0") is False
    assert _flag(mods, "charge_port_lid", "1") is True


def test_json_field_branch_untouched(mods):
    assert _flag(mods, "sentry", '{"sentinelStatus": 0}') is False
    assert _flag(mods, "sentry", '{"sentinelStatus": 1}') is True
    assert _flag(mods, "sentry", "not json") is None


# ---------------------------------------------------------------------------
# ④ 尾门聚合：0/2/3 关，其余开；锁信号优先
# ---------------------------------------------------------------------------

@pytest.mark.parametrize("value,expected", [
    (0, False), (1, True), (2, False), (3, False),
    (4, True),      # ★ 旧写法塌缩成 n==1 → False，与 App 规则不符
    ("4", True),
])
def test_trunk_switch_only(mods, value, expected):
    assert _flag(mods, "door_trunk", value) is expected


@pytest.mark.parametrize("lock_value,expected", [
    (0, False), ("0.0", False), (1, True), ("1", True),
])
def test_trunk_lock_priority(mods, lock_value, expected):
    assert _flag(mods, "door_trunk", 5, {"lock_trunk": {"value": lock_value}}) is expected


def test_trunk_lock_unparsable_falls_back_to_switch(mods):
    """锁信号读不出来时退回开关值判定（5 → 开），而不是猜。"""
    assert _flag(mods, "door_trunk", 5, {"lock_trunk": {"value": "脏"}}) is True


# ---------------------------------------------------------------------------
# ⑤ 源码级：不得再退回 bool(val)
# ---------------------------------------------------------------------------

def test_source_no_bool_fallback(mods):
    src = (_INTEG / "binary_sensor.py").read_text(encoding="utf-8")
    is_on = src.split("def is_on(self)", 1)[1].split("if sem == Semantics.LOCKED", 1)[0]
    assert "bool(val)" not in is_on, "is_on 不得再用 bool(val) 猜真值"
    assert "coerce_flag_number(val)" in is_on
    trunk = src.split('if sem == Semantics.TRUNK:', 1)[1].split('if sem == Semantics.PLUGGED', 1)[0]
    assert "n not in (0, 2, 3)" in trunk, "尾门口径须与 App 规则一致"
