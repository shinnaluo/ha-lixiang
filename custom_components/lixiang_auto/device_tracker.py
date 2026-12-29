"""Li Auto 车辆位置 device_tracker — 数据源 VSS Vehicle.Location.CurrentLocationInfo.

位置为 WGS84 坐标 (车机 GPS 原始坐标, 未经国测局偏移); GPS 无效 (v=false) 时
实体置 unknown.
"""

from __future__ import annotations

import json
import logging
import math

from homeassistant.components.device_tracker import TrackerEntity
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity_platform import AddEntitiesCallback
from homeassistant.helpers.update_coordinator import CoordinatorEntity

from .const import CONF_VIN, DOMAIN, LOGGER_NAME
from .entity_helper import route_id_of_vin

_LOGGER = logging.getLogger(LOGGER_NAME)

# ---------- 漂移防护配置 ----------
# 服务端不提供 sat/hdop，无法判断精度，因此默认【关闭】跳变过滤。
# 若你的车常在地下车库等弱信号环境，出现明显漂移，可改为 True。
DRIFT_GUARD = False
MAX_JUMP_M = 500.0        # 单次跳变超过此距离(m)视为异常


def _haversine_m(a: tuple[float, float], b: tuple[float, float]) -> float:
    """两点球面距离（米）。"""
    import math
    lat1, lon1 = a
    lat2, lon2 = b
    r = 6371000.0
    p1, p2 = math.radians(lat1), math.radians(lat2)
    dp = math.radians(lat2 - lat1)
    dl = math.radians(lon2 - lon1)
    h = math.sin(dp/2)**2 + math.cos(p1)*math.cos(p2)*math.sin(dl/2)**2
    return 2 * r * math.asin(math.sqrt(h))


# ---------- 原始值归一 ----------
# ★ 2026-12-26（自检第 26 轮）：服务端 GPS JSON 的数值字段并没有类型保证
#   （同一份 payload 里 lat 是 28.014 而别处可能是 "0" 字符串）。第 13 轮
#   只归一了 lat/lon，海拔/朝向/速度/卫星数 仍然原样透出到
#   `extra_state_attributes`，卡片与用户模板拿到 str 时做数值比较会 TypeError
#   （`"0" > 0` 在 Python 里也是 TypeError），脏值（"N/A"）更是把噪声直接
#   摆到实体属性上。这里统一收口：认得出的转成数字，认不出的给 None（属性
#   缺值），绝不把原始字符串丢出去。

_TRUE_WORDS = frozenset({"true", "on", "yes", "open", "opened", "1"})
_FALSE_WORDS = frozenset({"false", "off", "no", "closed", "close", "0", ""})


def _as_float(val: object) -> float | None:
    """把 GPS 数值字段归一成 float；认不出/非有限数返回 None。"""
    if val is None or isinstance(val, bool):
        return None
    if isinstance(val, (int, float)):
        try:
            out = float(val)
        except (ValueError, OverflowError):   # NaN / inf（float 构造本身不抛）
            return None
        return out if math.isfinite(out) else None
    if isinstance(val, str):
        text = val.strip()
        if not text:
            return None
        try:
            out = float(text)
        except ValueError:
            return None
        return out if math.isfinite(out) else None
    return None                      # list / dict 等异常形态


def _as_int(val: object) -> int | None:
    """同 `_as_float`，但截断成整数（卫星数这类计数字段）。"""
    out = _as_float(val)
    return None if out is None else int(out)


def _as_flag(val: object) -> int | None:
    """把有效性标志 `v` 归一成 0/1；认不出的返回 None。

    ★ 第 16 轮同一个坑：旧写法 `if not loc.get("v")` 是「非空即真」——
    JSON 里写成 `"v": "false"` 或 `"v": "0"` 都会被当成「定位有效」，
    于是 GPS 已丢失（地下车库/隧道）时把上一处漂移坐标当真位置交出去。
    这里只认布尔/数字/真值词，其余（含 None、中文串）→ None，调用方按
    「无效」处理（fail-safe：宁可 unknown，也不报假位置）。
    """
    if isinstance(val, bool):
        return 1 if val else 0
    if isinstance(val, (int, float)):
        if isinstance(val, float) and not math.isfinite(val):
            return None
        return 1 if val != 0 else 0
    if isinstance(val, str):
        low = val.strip().lower()
        if low in _TRUE_WORDS:
            return 1
        if low in _FALSE_WORDS:
            return 0
        try:
            num = float(low)
        except ValueError:
            return None
        if not math.isfinite(num):
            return None
        return 1 if num != 0 else 0
    return None


async def async_setup_entry(
    hass: HomeAssistant,
    config_entry: ConfigEntry,
    async_add_entities: AddEntitiesCallback,
) -> None:
    coordinator = hass.data[DOMAIN][config_entry.entry_id]["coordinator"]
    vin = config_entry.data.get(CONF_VIN) or ""
    async_add_entities([LiCarTracker(coordinator, vin)])


class LiCarTracker(CoordinatorEntity, TrackerEntity):
    """理想 L6 位置追踪"""

    _attr_has_entity_name = True
    _attr_name = "车辆位置"
    _attr_icon = "mdi:navigation-variant"
    # ★ 2026-12-08：定位细节属性不进历史库（state 里仍然保留，地图/卡片照常读）。
    _unrecorded_attributes = frozenset({
        "海拔", "朝向", "速度", "卫星数", "GPS时间",
        "上报时间", "定位有效", "连续无效次数", "漂移过滤",
    })

    def __init__(self, coordinator, vin: str) -> None:
        super().__init__(coordinator)
        self._rid = route_id_of_vin(vin)

        self._attr_unique_id = f"{DOMAIN}_{self._rid}_location"
        self._attr_device_info = {
            "identifiers": {(DOMAIN, vin or "default")},
        }
        self._last_ll: tuple[float, float] | None = None
        self._invalid_count = 0
        # ★ 2026-12-08：一次 state 写入会读 latitude / longitude / attributes
        #   三次 —— 每轮都重复 json.loads 同一个值。按 data 对象缓存解析结果。
        self._loc_cache_key: object | None = None
        self._loc_cache_val: dict | None = None

    def _loc(self) -> dict | None:
        """解析出的定位（同一份 coordinator.data 内复用，避免重复 json.loads）。"""
        data = self.coordinator.data
        if self._loc_cache_key is data:
            return self._loc_cache_val
        val = self._parse_loc()
        self._loc_cache_key = data
        self._loc_cache_val = val
        return val

    def _parse_loc(self) -> dict | None:
        """解析 VSS 定位数据。

        ★ 数据质量说明（2026-09-23 实测）
        ----------------------------------
        服务端返回的 JSON:
            {"alt":32.0, "dir":85.4, "hdop":0, "lat":28.014, "lon":120.678,
             "sat":0, "spd":0.0, "utc":..., "v":true}

        质量字段:
          · v    有效性标志（true/false）★ 主要判据
          · sat  卫星数（服务端恒为 0，不上报）
          · hdop 水平精度因子（服务端恒为 0，不上报）

        因此无法判断实时精度，只能靠 v 字段。
        GPS 丢失（地下车库/隧道）时服务端应返回 v=false → 我们显示 unknown。

        ★ 漂移防护（DRIFT_GUARD）
        --------------------------
        可选：丢弃与上一位置距离突变过大的点（默认关闭）。
        原因：本车数据实测坐标稳定（车停 20 分钟坐标一致），
              且服务端已做有效性过滤，额外过滤可能误伤正常跳变。
              如需开启，把 DRIFT_GUARD 设为 True 并调 MAX_JUMP_M。
        """
        sig = (self.coordinator.data or {}).get("vss", {}).get("location")
        if not sig or not isinstance(sig.get("value"), str):
            return None
        try:
            loc = json.loads(sig["value"])
        except ValueError:
            return None
        # ① 有效性检查（主要防护）
        #   ★ 2026-12-26（自检第 26 轮）：`v` 也要归一，不能用 `not loc.get("v")`
        #     的「非空即真」判据 —— 字符串 "false"/"0" 都是真值。
        valid = _as_flag(loc.get("v"))
        if not valid or loc.get("lat") is None or loc.get("lon") is None:
            _LOGGER.debug("定位无效 (v=%r)", loc.get("v"))
            self._invalid_count += 1
            return None
        # ② 坐标合法性与类型归一
        #   ★ 2026-12-26（自检第 13 轮）：这里原先只 `float()` 求一遍用于
        #     校验，**解析结果里的 lat/lon 仍是原始类型**，而实体属性
        #     `latitude` / `longitude` 直接 `loc.get("lat")` 抛出。
        #     服务端一旦把坐标写成字符串（JSON 里 "lat":"28.014"），
        #     HA 的 zone 判定（`lat >= zone.min_lat`）就会 TypeError，
        #     实体每次刷新都报错；非数字字符串更会让 `float()` 抛
        #     ValueError，把整个实体打成不可用 —— 本该显示 unknown。
        #     故一次转成 float、写回解析结果，转换失败按「定位无效」处理。
        try:
            lat = float(loc["lat"])
            lon = float(loc["lon"])
        except (KeyError, TypeError, ValueError):
            _LOGGER.debug("定位坐标无法解析: lat=%r lon=%r",
                          loc.get("lat"), loc.get("lon"))
            self._invalid_count += 1
            return None
        # NaN/inf 是脏数据，先挡掉 —— 否则 `-90 <= nan` 恒假，会被下面
        # 报成「坐标越界」，排查时误导
        if not (math.isfinite(lat) and math.isfinite(lon)):
            _LOGGER.debug("定位坐标非有限数: lat=%r lon=%r", lat, lon)
            self._invalid_count += 1
            return None
        if not (-90 <= lat <= 90 and -180 <= lon <= 180):
            _LOGGER.warning("定位坐标越界: %s,%s", lat, lon)
            self._invalid_count += 1
            return None
        loc["lat"], loc["lon"] = lat, lon
        # ②b 其余展示字段也归一成数字/布尔（同源未修 → 第 26 轮补齐）
        loc["v"] = True
        loc["alt"] = _as_float(loc.get("alt"))
        loc["dir"] = _as_float(loc.get("dir"))
        loc["spd"] = _as_float(loc.get("spd"))
        loc["sat"] = _as_int(loc.get("sat"))
        # ③ 可选：漂移过滤
        if DRIFT_GUARD and self._last_ll:
            if _haversine_m(self._last_ll, (lat, lon)) > MAX_JUMP_M:
                _LOGGER.warning(
                    "定位跳变过大 (>%dm)，可能漂移，本次忽略: %s,%s",
                    MAX_JUMP_M, lat, lon)
                return None
        self._last_ll = (lat, lon)
        self._invalid_count = 0
        return loc

    @property
    def source_type(self) -> str:
        return "gps"

    @property
    def latitude(self) -> float | None:
        loc = self._loc()
        return loc.get("lat") if loc else None

    @property
    def longitude(self) -> float | None:
        loc = self._loc()
        return loc.get("lon") if loc else None

    @property
    def extra_state_attributes(self) -> dict:
        loc = self._loc()
        if not loc:
            return {}
        sig = (self.coordinator.data or {}).get("vss", {}).get("location") or {}
        return {
            "海拔": loc.get("alt"),
            "朝向": loc.get("dir"),
            "速度": loc.get("spd"),
            "卫星数": loc.get("sat"),      # 服务端恒为 0（不上报）
            "GPS时间": loc.get("utc"),
            "上报时间": sig.get("ts"),
            "定位有效": loc.get("v"),
            "连续无效次数": self._invalid_count,
            "漂移过滤": "已开启" if DRIFT_GUARD else "未开启",
        }
