"""实体共用工具（route_id 解析、设备信息、控制开关）

★ 2026-09-23 重构：合并原先散落的 3 套 route_id 实现
  （route_id_of / route_id_of_vin，以及已删除的旧 derive_route_id 变体）
  统一到这里，避免「改一处忘一处 → unique_id 分裂」。

算法（必须保持不变，否则现有实体的 unique_id 会变）：
  · 有 VIN      → "v" + sha256(vin)[:12]        例: v7162cef49ddb
  · 有多车列表   → 取列表中第一辆的 route_id
  · 无 VIN      → "e" + sha256(entry_id:0)[:12]
  · 都没有       → "default"

⚠️ 修改 route_id 算法会破坏所有已注册实体，务必谨慎。
"""

from __future__ import annotations

import hashlib
from typing import Any

from .const import (
    CONF_ENABLE_CONTROL,
    CONF_ENABLE_NOTIFY_POLL,
    CONF_ENABLE_TASK_MASTER,
    CONF_VIN,
    DEFAULT_ENABLE_CONTROL,
    DEFAULT_ENABLE_NOTIFY_POLL,
    DEFAULT_ENABLE_TASK_MASTER,
    DOMAIN,
)
from .flag_values import coerce_flag_number


def route_id_of_vin(vin: str | None) -> str:
    """从 VIN 派生 route_id（各平台实体 __init__ 里统一调用）。

    用法：
        self._rid = route_id_of_vin(vin)
        self._attr_unique_id = f"{DOMAIN}_{self._rid}_{description.key}"
    """
    v = str(vin or "")
    if v:
        return "v" + hashlib.sha256(v.encode()).hexdigest()[:12]
    return "default"


def route_id_of(entry: Any = None, config_entry: Any = None) -> str:
    """从 ConfigEntry 取 route_id（多车时取该 entry 对应车辆的）。

    优先级：
      ① data['routes'] 是列表（多车，新格式）→ 取第一辆的 route_id
      ② data['vin'] 存在（单车）→ 用 VIN 派生
      ③ 都没有 → 用 entry_id 派生（保持历史输出格式一致，勿改）
    """
    e = config_entry or entry
    if e is None:
        return "default"

    data = getattr(e, "data", None) or {}

    # ① 多车列表
    raw = data.get("routes")
    if isinstance(raw, list) and raw and isinstance(raw[0], dict):
        rid = raw[0].get("route_id")
        if rid:
            return str(rid)

    # ② 单车：VIN
    vin = str(data.get(CONF_VIN) or "")
    if vin:
        return "v" + hashlib.sha256(vin.encode()).hexdigest()[:12]

    # ③ 回退：entry_id（保持历史输出格式一致，勿改）
    eid = str(getattr(e, "entry_id", "") or data.get("entry_id") or "")
    if eid:
        return "e" + hashlib.sha256(f"{eid}:0".encode()).hexdigest()[:12]

    return "default"


def option_flag(options: Any, key: str, default: bool = True) -> bool:
    """读一个布尔选项：字符串形态的假值（"false"/"0"/"off"）算「关」。

    ★ 2026-12-26（自检第 35 轮）：集成里三个布尔选项
      （`enable_control` / `enable_task_master` / `enable_notify_poll`）
      的读法原来各写一遍、全是 `bool(opts.get(key, default))` ——「非空即真」。
      options 里若是 YAML 导入 / 手改 `.storage` / 旧迁移留下的字符串形态，
      `bool("false")` 为真 → 选项里明明关掉了，后台照样按原节奏请求
      （通知轮询 60s 一次、任务列表轮询照旧）。统一走 `flag_values` 归一；
      **认不出的值**（None、中文状态串）才落回 `default`，与改动前口径一致。
    """
    getter = getattr(options, "get", None)
    if not callable(getter):
        return default
    try:
        raw = getter(key, default)
    except Exception:  # noqa: BLE001
        return default
    n = coerce_flag_number(raw)
    return default if n is None else bool(n)


def control_enabled(entry: Any) -> bool:
    """是否允许车控（enable_control 选项，默认开启）。

    ★ 第 34 轮：这里（以及 `gate._enabled` 里那份重复实现）原来是
      `bool(opts.get(...))` —— 又一次「非空即真」。options 里若存的是字符串形态
      `"false"` / `"0"` / `"off"`，`bool("false")` 为真 → 用户在选项里看着是
      「关掉了远程控制」，实际每个写操作照样下发。门禁判「关」还是「开」
      属于安全语义，统一走 `flag_values` 归一（第 35 轮收敛到 `option_flag`）。
    """
    return option_flag(getattr(entry, "options", None), CONF_ENABLE_CONTROL,
                       DEFAULT_ENABLE_CONTROL)


def task_master_enabled(entry: Any) -> bool:
    """任务大师轮询开关（`enable_task_master`，默认开）。"""
    return option_flag(getattr(entry, "options", None), CONF_ENABLE_TASK_MASTER,
                       DEFAULT_ENABLE_TASK_MASTER)


def notify_poll_enabled(entry: Any) -> bool:
    """通知轮询开关（`enable_notify_poll`，默认开）。"""
    return option_flag(getattr(entry, "options", None), CONF_ENABLE_NOTIFY_POLL,
                       DEFAULT_ENABLE_NOTIFY_POLL)


__all__ = [
    "route_id_of",
    "route_id_of_vin",
    "option_flag",
    "control_enabled",
    "task_master_enabled",
    "notify_poll_enabled",
]
