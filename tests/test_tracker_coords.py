"""device_tracker 定位解析的类型安全（2026-12-26 自检第 13 轮）。

★ 背景（用户视角）：
  `LiCarTracker._parse_loc` 原先是这样「校验」坐标的：

      lat, lon = float(loc["lat"]), float(loc["lon"])
      if not (-90 <= lat <= 90 and -180 <= lon <= 180):
          return None

  两个问题：
    ① `float()` 算出来的值**只用于判断，没写回**。实体属性
       `latitude` / `longitude` 仍然 `return loc.get("lat")` —— 原样透出。
       服务端一旦把坐标写成字符串（JSON 里 "lat":"28.014"），HA 地图卡片
       拿到的就是 str，而 HA 的 zone 判定是 `lat >= zone.min_lat` →
       每次刷新都 TypeError（实体直接报错，地图上不显示车）。
    ② 非数字字符串（"lat":"28.01x"）会让 `float()` 抛 ValueError，
       而这里唯一的兜底是 `json.loads` 的 ValueError —— 于是异常一路
       冒到 `latitude` property，把实体打成 unavailable，本该是 unknown。

★ 本文件守的不变量：
  ① 字符串坐标被归一成 float 再交出去（latitude/longitude 类型是 float）
  ② 解析不出来的坐标 → 按「定位无效」处理（None + 计数 +1），绝不抛异常
  ③ 正常数字坐标 / 无信号 / 越界 / NaN 的语义保持不变
  ④ 同一份 coordinator.data 只解析一次（缓存不被这次改动破坏）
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
    # 复原 sys.modules，避免把桩留给后面的模块（第 12 轮踩过的坑）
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


def _make(tracker, payload):
    ent = tracker.LiCarTracker(_FakeCoordinator(payload), VIN)
    return ent


# ---------------------------------------------------------------------------
# ① 字符串坐标必须归一成 float 再交给 HA
# ---------------------------------------------------------------------------

def test_string_coords_are_coerced_to_float(tracker):
    ent = _make(tracker, json.dumps({"v": True, "lat": "28.014", "lon": "120.678"}))
    assert isinstance(ent.latitude, float) and ent.latitude == pytest.approx(28.014)
    assert isinstance(ent.longitude, float) and ent.longitude == pytest.approx(120.678)


def test_numeric_coords_unchanged(tracker):
    ent = _make(tracker, json.dumps({"v": True, "lat": 28.014, "lon": 120.678}))
    assert ent.latitude == pytest.approx(28.014)
    assert ent.longitude == pytest.approx(120.678)


def test_string_coords_int_form(tracker):
    """整数字符串也不能原样透出（"28" 是 str，HA zone 比对会 TypeError）。"""
    ent = _make(tracker, json.dumps({"v": True, "lat": "28", "lon": "120"}))
    assert ent.latitude == 28.0 and isinstance(ent.latitude, float)


# ---------------------------------------------------------------------------
# ② 解析不出来 → 定位无效，不抛异常
# ---------------------------------------------------------------------------

def test_unparsable_string_is_invalid_not_crash(tracker):
    ent = _make(tracker, json.dumps({"v": True, "lat": "28.01x", "lon": "120.678"}))
    assert ent.latitude is None and ent.longitude is None
    assert ent.extra_state_attributes == {}
    assert ent._invalid_count == 1


def test_null_coord_is_invalid(tracker):
    ent = _make(tracker, json.dumps({"v": True, "lat": None, "lon": 120.678}))
    assert ent.latitude is None
    assert ent._invalid_count == 1


def test_list_coord_is_invalid(tracker):
    """JSON 里写成数组（[28.014]）同样不能抛异常。"""
    ent = _make(tracker, json.dumps({"v": True, "lat": [28.014], "lon": 120.678}))
    assert ent.latitude is None
    assert ent._invalid_count == 1


def test_nan_coord_is_invalid(tracker):
    """NaN 能过 float()，但不是坐标（范围比较对 NaN 恒假）。"""
    ent = _make(tracker, '{"v": true, "lat": NaN, "lon": 120.678}')
    assert ent.latitude is None
    assert ent._invalid_count == 1


def test_out_of_range_is_invalid(tracker):
    ent = _make(tracker, json.dumps({"v": True, "lat": 91.0, "lon": 120.678}))
    assert ent.latitude is None
    assert ent._invalid_count == 1


def test_invalid_flag_still_unknown(tracker):
    ent = _make(tracker, json.dumps({"v": False, "lat": 28.014, "lon": 120.678}))
    assert ent.latitude is None
    assert ent.extra_state_attributes == {}


def test_broken_json_still_returns_none(tracker):
    ent = _make(tracker, "{not json")
    assert ent.latitude is None


# ---------------------------------------------------------------------------
# ③ 缓存：同一份 coordinator.data 只解析一次
# ---------------------------------------------------------------------------

def test_same_data_parsed_once(tracker):
    ent = _make(tracker, "{not json")
    for _ in range(3):
        assert ent.latitude is None
    ent._invalid_count  # 未变（坏 JSON 不计入无效次数）
    assert ent._invalid_count == 0

    ent2 = _make(tracker, json.dumps({"v": False, "lat": 1, "lon": 2}))
    for _ in range(3):
        assert ent2.latitude is None
    assert ent2._invalid_count == 1, "同一份 data 不该重复计数"


def test_new_data_reparses(tracker):
    coord = _FakeCoordinator(json.dumps({"v": False, "lat": 1, "lon": 2}))
    ent = tracker.LiCarTracker(coord, VIN)
    assert ent.latitude is None and ent._invalid_count == 1
    coord.data = _FakeCoordinator(
        json.dumps({"v": True, "lat": 28.014, "lon": 120.678})).data
    assert ent.latitude == pytest.approx(28.014)


# ---------------------------------------------------------------------------
# ④ 源码级：不得再把原始 JSON 值直接当坐标抛出
# ---------------------------------------------------------------------------

def test_source_no_raw_passthrough(tracker):
    src = (_INTEG / "device_tracker.py").read_text(encoding="utf-8")
    # 归一必须写回解析结果（否则 latitude 还是原始类型）
    assert 'loc["lat"], loc["lon"] = lat, lon' in src
    # 坐标解析必须自己兜住 ValueError（不能只靠 json.loads 的 try）
    seg = src.split("# ② 坐标合法性与类型归一", 1)[1].split("# ③", 1)[0]
    assert "except (KeyError, TypeError, ValueError)" in seg
    assert "self._invalid_count += 1" in seg
