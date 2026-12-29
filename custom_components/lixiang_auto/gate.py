"""车控门禁（enable_control 安全开关）

背景
----
远程控制车辆是**高风险操作**（锁车/解锁/开窗/空调）。
用户在 OptionsFlow 里可关闭 `enable_control`，
关闭后所有写操作应被拒绝（只读模式），防止误操作或自动化失控。

用法
----
在实体的写方法前加装饰器：

    from .gate import require_control

    class LiCarDoorLock(...):
        @require_control
        async def async_lock(self, **kwargs):
            ...
"""

from __future__ import annotations

import functools
import logging
from typing import Any, Callable

from homeassistant.exceptions import HomeAssistantError

from .const import DOMAIN, LOGGER_NAME
from .entity_helper import control_enabled

_LOGGER = logging.getLogger(LOGGER_NAME)


class ControlDisabledError(HomeAssistantError):
    """控制被禁用（enable_control=False）。"""

    def __init__(self) -> None:
        super().__init__(
            "远程控制已被禁用（集成选项 → 允许远程控制）。"
            "如需控制请先在 HA 中开启该选项。"
        )


def _entry_of(entity: Any, coord: Any) -> Any:
    """定位实体所属的 ConfigEntry：coordinator 优先，回退 `hass.data` → config_entries。

    ★ 2026-12-26（自检第 34 轮）：旧回退分支写的是 `d.get("entry")`，而
      `hass.data[DOMAIN][entry_id]` 里只有 coordinator/client/li_api/features/
      vehicle_config/ability/vehicle_relation 七个键，**没有 "entry"** ——
      这条回退永远取不到条目，等价于「静默放行」：只要某实体的 coordinator
      没带 `_entry`（换 coordinator 实现、测试替身、上游改造），
      `enable_control=False` 就会失效而无人察觉。
      `hass.data[DOMAIN]` 的 key 本身就是 entry_id，改用它去
      `hass.config_entries.async_get_entry()` 取真条目。
    """
    entry = getattr(coord, "_entry", None) if coord is not None else None
    if entry is not None:
        return entry
    hass = getattr(entity, "hass", None)
    if hass is None:
        return None
    buckets = (getattr(hass, "data", {}) or {}).get(DOMAIN, {})
    if not isinstance(buckets, dict):
        return None
    getter = getattr(getattr(hass, "config_entries", None), "async_get_entry", None)
    if not callable(getter):
        return None
    for entry_id, bucket in buckets.items():
        if isinstance(bucket, dict) and bucket.get("coordinator") is coord:
            try:
                return getter(entry_id)
            except Exception:  # noqa: BLE001
                return None
    return None


def _enabled(entity: Any) -> bool:
    """检查该实体所属条目是否允许控制。"""
    try:
        entry = _entry_of(entity, getattr(entity, "coordinator", None))
        if entry is None:
            return True          # 找不到条目 → 不阻止（保守放行）
        return control_enabled(entry)
    except Exception:  # noqa: BLE001
        return True


def require_control(func: Callable) -> Callable:
    """装饰器：enable_control 关闭时拒绝写操作。"""

    @functools.wraps(func)
    async def wrapper(self, *args, **kwargs):
        if not _enabled(self):
            _LOGGER.warning(
                "拒绝控制操作 %s（enable_control=False）", func.__name__)
            raise ControlDisabledError()
        return await func(self, *args, **kwargs)

    return wrapper
