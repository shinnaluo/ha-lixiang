"""M 系（理想ONE）开/关成对动作的 cmdKey 方向判定 —— 纯函数，无 HA 依赖。

为什么需要这个模块
------------------
X 系与 M 系对「开」和「关」的建模方式**不一样**：

  · X 系：**同一个 cmdKey**，靠 cmdData 里的位置/开关值区分方向
      lock        `remoteVehLockControl`  `{"lockSw": "0"}` 落锁 / `"1"` 解锁
      window      `remoteVehWdwControl`   四窗位置 99 = 全开 / 0 = 全关
      trunk       `remoteVehPlgControl`   `{"plgPosi": "100"}` 开 / `"0"` 关
      滑门        `remoteVehPlgControl`   `{"lSlidingDoor"/"rSlidingDoor": 100/0}`

  · M 系：**开和关是两个独立的 cmdKey**（官方能力表 LXMVehicleConfig2025.json /
    MControlKeyConst 实证），而且这些键**不带 cmdData**
    （`_M01_CMDDATA_KEYS` 只有 remote_ac_ctrl_new / fTkC / "55.0"）。

于是把 X 系的「同键 + 位置值」直接丢给 M 系会出致命错：`remoteVehLockControl`
只会被 `_M01_CMDKEY_MAP` 折成 `remote_central_lock_lock`，**cmdData 整段丢弃**
⇒ 车主点「解锁」，车实际执行「落锁」；关窗变成开窗、关尾门变成开尾门。
（`li_api` 里原本有一张 `_M01_CMDKEY_INVERSE` 成对表，但从没被任何代码用过 ——
本模块把这张表接上，方向判据全部取自报文里的位置/开关值。）

判据（均为我方已有实测口径，不新猜语义）：
  · `lockSw`：`lock.py` 实测 `"0"`=落锁 / `"1"`=解锁 → 反向 = 「解锁」语义值
  · `*WindPosi` / `plgPosi` / `*SlidingDoor`：位置型，0 = 关/收起，非 0 = 开
"""
from __future__ import annotations

from typing import Any

#: X 系 cmdKey → (正向 M 键, 反向 M 键)。
#: 表来源与 `li_api._M01_CMDKEY_MAP` / 官方能力表的成对键一致。
DIRECTIONAL_ROUTES: dict[str, tuple[str, str]] = {
    "remoteVehLockControl": ("remote_central_lock_lock", "remote_central_lock_unlock"),
    "remoteVehWdwControl": ("remote_window_open", "remote_window_close"),
    "remoteVehPlgControl": ("remote_plg_open", "remote_plg_close"),
}

#: 位置型字段（0 = 关，非 0 = 开）
_POSITION_FIELDS = (
    "flWindPosi", "frWindPosi", "rlWindPosi", "rrWindPosi",
    "plgPosi", "lSlidingDoor", "rSlidingDoor",
)

#: `lockSw` 里表示「解锁」（= 反向动作）的取值
_UNLOCK_VALUES = frozenset({"1", "true", "on", "unlock", "unlocked"})


def _number(value: Any) -> float | None:
    """取数值（兼容 "0" / 0 / 0.0 / 带空白）；非数字返回 None。"""
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        return float(value)
    try:
        return float(str(value).strip())
    except (TypeError, ValueError):
        return None


def _present_positions(data: dict) -> list[float | None]:
    return [(_number(data.get(f)) if f in data else None) for f in _POSITION_FIELDS
            if f in data]


def _all_positions_closed(values: list[float | None]) -> bool:
    """所有出现的位置字段都「为 0」才算关；有任一非 0 或不可解析就算开。"""
    if not values:
        return False
    parsed = [v for v in values if v is not None]
    if not parsed:
        return False
    return all(v == 0 for v in parsed)


def _is_reverse(command_key: str, data: dict) -> bool:
    if command_key == "remoteVehLockControl":
        return str(data.get("lockSw", "")).strip().lower() in _UNLOCK_VALUES
    return _all_positions_closed(_present_positions(data))


def resolve_key(command_key: Any, command_data: Any) -> str | None:
    """返回该报文在 M 系应使用的 cmdKey（开 或 关）。

    非成对动作（空调/座椅/充电/哨兵…）返回 None —— 调用方继续走
    `_M01_CMDKEY_MAP` 的普通映射，不改变既有行为。
    """
    key = str(command_key or "").strip()
    slot = DIRECTIONAL_ROUTES.get(key)
    if slot is None:
        return None
    forward, reverse = slot
    data = command_data if isinstance(command_data, dict) else {}
    return reverse if _is_reverse(key, data) else forward
