"""device_tracker 定位属性与有效性标志的类型归一（2026-12-26 自检第 26 轮）。

★ 背景（用户视角）：
  第 13 轮只归一了 `lat`/`lon`，同一份 GPS JSON 里其余字段仍然原样透出：

    {"alt": "32.0", "dir": "85.4", "hdop": 0, "lat": 28.014, "lon": 120.678,
     "sat": "0", "spd": "0", "utc": "...", "v": "false"}

  ① `extra_state_attributes` 里 海拔/朝向/速度/卫星数 直接 `loc.get(k)`：
     服务端给字符串时，卡片和用户模板拿到的是 `"0"`（str）—— `"0" > 0`
     在 Python 里是 TypeError，`|float` 滤镜会静默变 0；脏值（"N/A"）更是
     把噪声摆到实体属性上。
  ② 更要命的是有效性判据 `if not loc.get("v")` 是**非空即真**：
     `"v": "false"` / `"v": "0"` 都被当成「定位有效」。GPS 已丢失（地下车库、
     隧道）时服务端若把布尔写成字符串，我们就把上一处漂移坐标当真位置报出去。
     这与第 16 轮二元传感器「非空即真」是同一个坑。

★ 本文件守的不变量：
  ① 数值字段（海拔/朝向/速度/卫星数）一律归一成 float / int，脏值 → None
  ② 卫星数是整数计数，不能是 float
  ③ 「定位有效」是真布尔；字符串 "false"/"0" 必须判为无效（不报假位置）
  ④ 认不出的 v（None、中文串）按无效处理（fail-safe → unknown）
  ⑤ GPS时间 是时间串，保持原样
"""
from __future__ import annotations

import importlib.util
import json
import sys
import types
from pathlib import Path

import pytest

_INTEG = (Path(__file__).resolve().parent.parent
          / "custom_components" / "lixiang_auto")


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

    class _Entity:
        _attr_has_entity_name = False

        def async_write_ha_state(self):
            pass

    class _CoordinatorEntity:
        def __init__(self, coordinator=None, *a, **k):
            self.coordinator = coordinator

        @property
        def available(self):
            return True

    class _TrackerEntity(_Entity):
        _attr_location_name = None
        _attr_location_accuracy = 0
        _attr_latitude = None
        _attr_longitude = None

        def __init__(self, *a, **k):
            pass

    _sub("homeassistant.core", HomeAssistant=_Base, callback=lambda f: f)
    _sub("homeassistant.const", PERCENTAGE="%")
    _sub("homeassistant.config_entries", ConfigEntry=_Base)
    _sub("homeassistant.exceptions", HomeAssistantError=Exception)
    _sub("homeassistant.helpers")
    _sub("homeassistant.helpers.device_registry", DeviceInfo=_Base,
         async_get=lambda *a, **k: None)
    _sub("homeassistant.helpers.entity_platform", AddEntitiesCallback=_Base)
    _sub("homeassistant.helpers.entity", Entity=_Entity)
    _sub("homeassistant.helpers.update_coordinator",
         CoordinatorEntity=_CoordinatorEntity, CoordinatorUpdateFailed=Exception)
    _sub("homeassistant.components")
    _sub("homeassistant.components.device_tracker", TrackerEntity=_TrackerEntity)


def _load():
    _install_ha_stubs()
    pkg = types.ModuleType("lixiang_auto")
    pkg.__path__ = [str(_INTEG)]
    sys.modules["lixiang_auto"] = pkg
    for name in ("const", "entity_helper", "device_tracker"):
        spec = importlib.util.spec_from_file_location(
            f"lixiang_auto.{name}", _INTEG / f"{name}.py")
        mod = importlib.util.module_from_spec(spec)
        sys.modules[f"lixiang_auto.{name}"] = mod
        spec.loader.exec_module(mod)
    return sys.modules["lixiang_auto.device_tracker"]


@pytest.fixture(scope="module")
def tracker():
    saved = dict(sys.modules)
    mod = _load()
    yield mod
    for key in list(sys.modules):
        if key.startswith("homeassistant") or key.startswith("lixiang_auto"):
            if key in saved:
                sys.modules[key] = saved[key]
            else:
                del sys.modules[key]


class _FakeCoordinator:
    def __init__(self, payload=None):
        self.data = {"vss": {} if payload is None else {
            "location": {"value": payload, "ts": "2026-12-26T06:00:00"}}}


VIN = "TESTVIN1234567890"
COORDS = {"lat": 28.014, "lon": 120.678}


def _make(tracker, payload):
    return tracker.LiCarTracker(_FakeCoordinator(payload), VIN)


def _attrs(tracker, **gps):
    body = dict(COORDS)
    body.update(gps)
    body.setdefault("v", True)
    return _make(tracker, json.dumps(body)).extra_state_attributes


# ---------------------------------------------------------------------------
# ① 数值字段归一成 float / int
# ---------------------------------------------------------------------------

def test_string_numeric_attrs_become_float(tracker):
    attrs = _attrs(tracker, alt="32.0", dir="85.4", spd="0")
    assert isinstance(attrs["海拔"], float) and attrs["海拔"] == pytest.approx(32.0)
    assert isinstance(attrs["朝向"], float) and attrs["朝向"] == pytest.approx(85.4)
    assert isinstance(attrs["速度"], float) and attrs["速度"] == pytest.approx(0.0)


def test_native_numeric_attrs_unchanged(tracker):
    attrs = _attrs(tracker, alt=32.0, dir=85.4, spd=0.0)
    assert attrs["海拔"] == pytest.approx(32.0)
    assert attrs["朝向"] == pytest.approx(85.4)
    assert attrs["速度"] == pytest.approx(0.0)


def test_satellite_count_is_int(tracker):
    """卫星数是计数，不能透出 "0" 字符串、也不该是 0.0 浮点。"""
    attrs = _attrs(tracker, sat="0")
    assert attrs["卫星数"] == 0 and isinstance(attrs["卫星数"], int)
    attrs = _attrs(tracker, sat=3.0)
    assert attrs["卫星数"] == 3 and isinstance(attrs["卫星数"], int)


def test_dirty_numeric_attr_becomes_none(tracker):
    """"N/A" 这类脏值给 None（属性缺值），不把字符串摆到实体属性上。"""
    attrs = _attrs(tracker, alt="N/A", dir="", spd=None, sat="--")
    assert attrs["海拔"] is None
    assert attrs["朝向"] is None
    assert attrs["速度"] is None
    assert attrs["卫星数"] is None


def test_non_finite_numeric_attr_becomes_none(tracker):
    """NaN/inf 是脏数据，不能当数值透出（模板比较恒错）。"""
    attrs = _attrs(tracker, alt=float("nan"), dir=float("inf"))
    assert attrs["海拔"] is None
    assert attrs["朝向"] is None


def test_gps_time_stays_raw(tracker):
    """GPS时间 是时间串，不是数值型字段，保持原样。"""
    stamp = "2026-12-26T06:00:00Z"
    attrs = _attrs(tracker, utc=stamp)
    assert attrs["GPS时间"] == stamp


# ---------------------------------------------------------------------------
# ② 有效性标志：非空即真是坑，字符串 "false"/"0" 必须判无效
# ---------------------------------------------------------------------------

def test_v_false_string_is_invalid(tracker):
    """旧实现 `not loc.get("v")` 把 "false" 当真 → GPS 丢了还报假位置。"""
    ent = _make(tracker, json.dumps(dict(COORDS, v="false")))
    assert ent.latitude is None and ent.longitude is None
    assert ent.extra_state_attributes == {}
    assert ent._invalid_count == 1


def test_v_zero_string_is_invalid(tracker):
    ent = _make(tracker, json.dumps(dict(COORDS, v="0")))
    assert ent.latitude is None
    assert ent._invalid_count == 1


def test_v_true_string_is_valid(tracker):
    ent = _make(tracker, json.dumps(dict(COORDS, v="true")))
    assert ent.latitude == pytest.approx(28.014)
    assert ent.extra_state_attributes["定位有效"] is True


def test_v_is_bool_in_attributes(tracker):
    """属性「定位有效」应是真布尔，不是原始 JSON 值。"""
    attrs = _attrs(tracker, v=True)
    assert attrs["定位有效"] is True


@pytest.mark.parametrize("bad", [None, "unknown", "未知", [], {}])
def test_v_unrecognised_treated_invalid(tracker, bad):
    """认不出的 v 一律按无效（fail-safe）：宁可 unknown，也不报假位置。"""
    ent = _make(tracker, json.dumps(dict(COORDS, v=bad)))
    assert ent.latitude is None
    assert ent._invalid_count == 1


# ---------------------------------------------------------------------------
# ③ 源码级守卫：不得回退到「非空即真」判据
# ---------------------------------------------------------------------------

def _code_only(path: Path) -> str:
    """去掉注释与字符串字面量后的源码（注释里提到旧写法不算代码）。"""
    import io
    import tokenize
    out = []
    with path.open("rb") as fh:
        for tok in tokenize.tokenize(fh.readline):
            if tok.type in (tokenize.COMMENT, tokenize.STRING):
                continue
            if tok.type == tokenize.ENCODING:
                continue
            out.append(tok.string)
    return " ".join(out)


def test_source_no_truthiness_flag_guard(tracker):
    src = (_INTEG / "device_tracker.py").read_text(encoding="utf-8")
    seg = src.split("# ① 有效性检查", 1)[1].split("# ② 坐标", 1)[0]
    assert "_as_flag(loc.get(\"v\"))" in seg
    code = _code_only(_INTEG / "device_tracker.py")
    assert 'not loc . get ( "v" )' not in code, "别再按非空判真判定定位有效性"
    # 归一必须写回解析结果（字符串字面量已被剥掉，只断言 helper 用在赋值右侧）
    assert "= _as_float" in code and "= _as_int" in code


