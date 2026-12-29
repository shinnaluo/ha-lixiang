"""Mobile-only settings. Read back state without resubmitting a job."""

import asyncio
from functools import partial
import json
import re
import time

from homeassistant.exceptions import HomeAssistantError

from .charge_limit import supports_charge_job
from .const import DOMAIN
from .flag_values import normalize_code
from .signals import SIGNALS

START = "scheduled_charge_start"
END = "scheduled_charge_end"
MODE = "charge_order_mode"
SWITCH = "scheduled_charge_switch"
SCHEDULE = (START, END, MODE, SWITCH)
PHOTO = "svm_filekey"
PREFIX = "Vehicle.Powertrain.ChargingPile.ScheduledCharging."
EXTRA = {
    "reserveStartTime2026": PREFIX + "ReserveStartTime26",
    "NewReserveFinishTime2026": PREFIX + "NewReserveFinishTime26",
    "reserveTimeStatue": PREFIX + "ReserveTimeStatus",
}
#: `HH:MM`（00:00–23:59）。`_hhmm` 归一后的形状，`value()` 也用它做校验。
HHMM_RE = re.compile(r"(?:[01]\d|2[0-3]):[0-5]\d")


def _hhmm(raw: object, template: object = None) -> str:
    """把时间字段归一成 `HH:MM`；认不出的返回 `""`。

    ★ 2026-12-26（自检第 48 轮）：预约时段的匹配原先拿**原始串**直接比 ——
      `(active["StartTime"], active["FinishTime"]) != (state[START], state[END])`。
      服务端同一份 JSON 里时间可能是 `"23:00"`、`"23:00:00"`、`" 23:00 "`
      或 JSON 对象解开后的 `"23:0"` 形态，于是「显示的时刻与 slot 里的时刻
      其实一样」也被判不匹配 → `HomeAssistantError("无法匹配当前预约时段，未发送")`，
      用户看到的是「点了没反应」。这里按时分归一，单/双位小时都认。

    参数 template: 原始 slot 时间的形态；若它带秒段（3 段），回填时也带 `:00` ——
      避免同一条报文里混着 `"22:00"` 与另一 slot 的 `"12:00:00"`。
    """
    if raw is None or isinstance(raw, bool):
        return ""
    text = str(raw).strip().strip('"').strip()
    parts = text.split(":")
    if len(parts) < 2:
        return ""
    try:
        hh = int(parts[0])
        mm = int(parts[1])
    except ValueError:
        return ""
    if not (0 <= hh <= 23 and 0 <= mm <= 59):
        return ""
    base = f"{hh:02d}:{mm:02d}"
    if template is not None:
        tpl = str(template).strip().strip('"').strip().split(":")
        if len(tpl) >= 3 and tpl[2].strip().isdigit():
            return base + ":00"
    return base


def _slot_is_active(slot: dict) -> bool:
    """该时段是否为「已启用」（`ReserveStatue` 的 0/1 代号，含 `.0` 形态）。"""
    return normalize_code(slot.get("ReserveStatue")) == "1"


def _match_active_slot(slots: list, start: object, end: object) -> dict | None:
    """按时刻匹配「当前正在生效」的那个时段；没有匹配返回 None。

    ★ 同一辆车可以有**两个**已启用时段（App 里「第二时段」）。旧实现取
      `next(s for s in slots if 状态 == "1")` —— 总是第一个已启用 slot，
      再要求它的时刻等于界面上的 START/END，否则报错。于是第二时段正在
      生效时（第一时段也启用着），用户改第二时段的时刻会被判「无法匹配」。
      现在按时刻找，找的就是界面上显示的那一段。
    """
    want = (_hhmm(start), _hhmm(end))
    if not all(want):
        return None
    for slot in slots:
        if not isinstance(slot, dict) or not _slot_is_active(slot):
            continue
        if (_hhmm(slot.get("StartTime")), _hhmm(slot.get("FinishTime"))) == want:
            return slot
    return None

#: 同一协调器最多保留 3 个仍在执行或等待中的设置请求（含正在执行的那条）。
MOBILE_SETTING_QUEUE_LIMIT = 3


def value(key, signal):
    raw = (signal or {}).get("value")
    if key == "sentry_switch":
        try:
            raw = (json.loads(raw) if isinstance(raw, str) else raw).get(
                "sentinelSwitch"
            )
        except (ValueError, AttributeError):
            return None
    if raw is None:
        return None
    if isinstance(raw, bool):
        return str(int(raw))
    text = str(raw).strip('"')
    if key in (START, END):
        return text if HHMM_RE.fullmatch(text) else None
    if key == PHOTO:
        return text if text not in ("", "null", "0") else None
    # ★ 2026-12-27（自检第 49 轮）：0/1 代号必须先归一。
    #   服务端同一份 VSS 里代号会出现 `1.0` / `"1.0"` / `" 1 "` 形态（第 39/45/47
    #   轮已实证）。原样往上抛的后果：
    #     · `schedule_body` 的守卫 `new[SWITCH] not in ("0","1")` 直接判
    #       「预约充电配置不完整，未发送」→ 车主点开关/改模式全被拒；
    #     · 刚巧通过的值又原样进 body（`OrderChargingSwitch: "1.0"`）下发给车端；
    #     · `state[key] == target` 的「已经是这个值」短路、以及 30s 确认窗口里
    #       `observed == target` 的比对恒不等 → 明明已经生效，30s 后仍报
    #       「未确认车辆状态变化，未重发」。
    #   `normalize_code` 只认数字形态（`.0` 去尾、bool/非数字留空），认不出就
    #   原样返回，不把 `"on"`/`"N/A"` 这类未知值硬掰成 0。
    return (normalize_code(text)
            or {"true": "1", "false": "0"}.get(text.lower(), text))


def _same_code(observed, target):
    """代号比对（`0`/`1`/`2` 这类，含 `.0` / 空白形态）；非代号退回原文相等。

    ★ 2026-12-27（自检第 49 轮）：确认窗口与「已经是这个值」短路原为
      `observed == target` 裸串比较。`value()` 已把读回来的代号归一，但
      `target` 来自实体侧的字符串/数字，两边形态仍可能不同（`"1.0"` vs `"1"`、
      `1` vs `"1"`）→ 明明已生效却等满 30s 报「未确认车辆状态变化」。
    """
    a = normalize_code(observed)
    b = normalize_code(target)
    if a and b:
        return a == b
    return observed == target


def _sentry_matches(observed, target):
    """哨兵开关：布防后 VSS 报 `sentinelSwitch=2`，`1` 只是请求值，两者都算「已开」。"""
    if _same_code(target, "1"):
        return _same_code(observed, "1") or _same_code(observed, "2")
    return _same_code(observed, target)


def schedule_body(key, target, state):
    """生成「预约充电」（controlType='3'）请求体 —— **两条通道共用**。

    ★ 2026-12-26（自检第 5 轮）：抽出来的原因
      LiMesh 通道（`command()`）一直守卫「配置不完整，未发送」，而 X 系
      HTTP 通道（`switch.py` 的 `__SCHEDULED__` 分支）却用硬编码兜底
      （模式 "2"、23:00–08:00、isContinue "0"）—— 车况里缺这些信号时点开关，
      就会拿**假的预约**覆盖车主已设的时刻表，且看起来成功。
      现在两条通道走同一份校验 + 同一份 body 生成，不会再漂移。

    校验：开关 0/1、模式 0/1/2、起止时间必须都是有效值，否则直接拒绝下发。
    `isContinue` 目前无 VSS 可读来源 → 仍固定 0（不凭空编）。
    """
    new = {**state, key: target} if key in SCHEDULE else dict(state)
    if (
        key not in SCHEDULE
        or new.get(SWITCH) not in ("0", "1")
        or new.get(MODE) not in ("0", "1", "2")
        or not new.get(START)
        or not new.get(END)
    ):
        raise HomeAssistantError("预约充电配置不完整，未发送")
    return {
        "statusControlRequest": 255,
        "controlType": "3",
        "OrderChargingSwitch": new[SWITCH],
        "OrderChargingMode": new[MODE],
        "reserveStartTime": new[START],
        "NewReserveFinishTime": new[END],
        "isContinue": 0,
    }


def command(key, target, state, extra):
    if key == PHOTO:
        return "mobileVehSvm", {
            "vehImage": "veh_svm_image",
            "timestap": int(time.time() * 1000),
        }
    if key == "sentry_switch":
        return "sentinelModeSetting", {
            "sentinelSwitch": int(target),
            "timestap": int(time.time() * 1000),
        }
    data = {"statusControlRequest": 255}
    if key == "battery_insulation":
        return "remote_charge_control", {
            **data,
            "controlType": "2",
            "batteryInsulation": target,
        }
    new = {**state, key: target}
    data.update(schedule_body(key, target, state))
    # Preserve a second slot. A single HA time cannot describe two active slots.
    if any(extra.values()):
        slots = _parse_reserve_slots(extra.get("reserveTimeStatue"))
        if slots:
            active = _match_active_slot(slots, state.get(START), state.get(END))
            if active is None:
                raise HomeAssistantError("无法匹配当前预约时段，未发送")
            # 回填时沿用原 slot 的时间形态（带秒段就仍带秒段）
            try:
                active["StartTime"] = _hhmm(new[START], active.get("StartTime")) or new[START]
                active["FinishTime"] = _hhmm(new[END], active.get("FinishTime")) or new[END]
            except TypeError:
                raise HomeAssistantError("无法匹配当前预约时段，未发送") from None
            data["reserveTimeStatue"] = json.dumps(slots, separators=(",", ":"))
            return "remote_charge_control", data
        for field, name in (
            ("reserveStartTime2026", START),
            ("NewReserveFinishTime2026", END),
        ):
            data[field] = new[name] if key == name else extra.get(field) or new[name]
        data["reserveTimeStatue"] = None
    return "remote_charge_control", data


def _parse_reserve_slots(status):
    """Return the room-reservation slot list in the shape sent to the vehicle.

    VSS ``ReserveTimeStatus`` currently comes back as a JSON string containing
    a wrapper object whose ``data`` member is another JSON string, e.g.
    ``'{"data":"[]"}'``.  The official RN code unwraps ``data`` and parses it
    again before treating it as a slot array.  Accept both the wrapped value
    and the plain array form used by older fixtures.
    """
    if status in (None, "", "null", "[]", []):
        return []
    try:
        slots = json.loads(status) if isinstance(status, str) else status
        if isinstance(slots, dict) and "data" in slots:
            slots = slots["data"]
        if isinstance(slots, str):
            text = slots.strip()
            if text in ("", "null", "[]"):
                return []
            slots = json.loads(text)
        if not isinstance(slots, list):
            raise ValueError
        return slots
    except (TypeError, ValueError):
        raise HomeAssistantError("无法匹配当前预约时段，未发送") from None


async def apply_setting(entity, key, target):
    coordinator = entity.coordinator
    # 所有移动端设置共用一个 FIFO 队列（含正在执行的一条）；队列最多 3 条，
    # 第 4 条直接拒绝。进入队列后等待前一条完成（含 VSS 确认窗口）。
    # MeshControl 仍有自己的发送锁。
    depth = getattr(coordinator, "_mobile_setting_queue_depth", 0)
    if not isinstance(depth, int) or depth < 0:
        depth = 0
    if depth >= MOBILE_SETTING_QUEUE_LIMIT:
        raise HomeAssistantError(
            f"车控排队已满（上限 {MOBILE_SETTING_QUEUE_LIMIT} 个），未发送"
        )
    coordinator._mobile_setting_queue_depth = depth + 1
    lock = getattr(coordinator, "_mobile_setting_queue_lock", None)
    if not isinstance(lock, asyncio.Lock):
        lock = asyncio.Lock()
        coordinator._mobile_setting_queue_lock = lock
    try:
        async with lock:
            try:
                await _apply(entity, key, target)
            finally:
                entity.async_write_ha_state()
    finally:
        coordinator._mobile_setting_queue_depth -= 1


async def _apply(entity, key, target):
    coordinator = entity.coordinator
    api = entity._api
    run = entity.hass.async_add_executor_job
    ticket = api._guard.snapshot()
    if key in SCHEDULE or key == "battery_insulation":
        ability = entity.hass.data[DOMAIN][coordinator._entry.entry_id].get("ability")
        if not supports_charge_job(ability, (coordinator.data or {}).get("vss") or {}):
            raise HomeAssistantError("车型或 OTA 未确认支持充电任务，未发送")
    for attr in ("_optimistic_on", "_optimistic"):
        if hasattr(entity, attr):
            setattr(entity, attr, None)
    entity._last_result = None

    async def read(keys):
        paths = {k: SIGNALS[k].path for k in keys}
        values = (await run(api.poll, list(paths.values())))["vss"]
        signals = {k: values.get(p) for k, p in paths.items()}
        state = {k: value(k, sig) for k, sig in signals.items()}
        updates = {k: signals[k] for k in keys if state[k] is not None and k != PHOTO}
        if updates:
            current = coordinator.data or {}
            coordinator.async_set_updated_data(
                {**current, "vss": {**(current.get("vss") or {}), **updates}}
            )
        return state

    extra = {}
    try:
        if key in SCHEDULE:
            raw = (await run(api.poll, list(EXTRA.values())))["vss"]
            extra = {k: (raw.get(p) or {}).get("value") for k, p in EXTRA.items()}
        state = await read(SCHEDULE if key in SCHEDULE else (key,))
    except Exception:
        raise HomeAssistantError("读取车辆配置失败，未发送") from None
    if key != PHOTO and _same_code(state[key], target):
        entity._last_result = {"status": "already_set"}
        return
    cmd, data = command(key, target, state, extra)
    if not api.mesh_enabled:
        raise HomeAssistantError("控制方式已变化，未发送")
    try:
        reply = await run(
            partial(
                api._mesh_command, cmd, data, True, 120 if key == PHOTO else 40, ticket
            )
        )
    except Exception as exc:
        code = getattr(exc, "result_code", None)
        entity._last_result = {"status": "failed"}
        if isinstance(code, int):
            detail = getattr(exc, "detail", "") or ""
            if isinstance(detail, str) and detail.strip():
                raise HomeAssistantError(
                    f"车辆返回 {code}：{detail.strip()}，未重发"
                ) from None
            raise HomeAssistantError(f"车辆返回 {code}，未重发") from None
        from .limesh.auth import REAUTH

        if str(exc) == REAUTH:
            raise HomeAssistantError(REAUTH) from None
        raise HomeAssistantError("车控请求未确认，请核对车辆状态，未重发") from None
    if key == PHOTO and reply.get("ok") is True:
        entity._last_result = {"status": "acknowledged"}
        return
    entity._last_result = {"status": "waiting_for_vehicle"}
    entity.async_write_ha_state()
    try:
        async with asyncio.timeout(30):
            while True:
                try:
                    observed = (await read((key,)))[key]
                except Exception:
                    observed = None
                if key == PHOTO:
                    matched = bool(state[key] and observed and observed != state[key])
                elif key == "sentry_switch":
                    # VSS reports {"sentinelSwitch": 2} once armed; "1" is only the
                    # requested value.  Both mean "open" for the switch.
                    matched = _sentry_matches(observed, target)
                else:
                    matched = _same_code(observed, target)
                if matched:
                    entity._last_result = {"status": "confirmed"}
                    return
                await asyncio.sleep(4)
    except TimeoutError:
        entity._last_result = {"status": "unconfirmed"}
        raise HomeAssistantError("未确认车辆状态变化，请核对理想 App，未重发") from None
