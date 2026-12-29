"""理想汽车空调实体（climate 平台）— 车控 cmd/send 实测打通.

命令（2026-09-22 实测 pushState=5 / resultCode=0）:
  开空调: remoteVehACSmartControl
    {"acCtrlValue":"ON","acCtrlType":"frtACSw",
     "acCountdownTimer":"15","acCtrlTemp":26}
  关空调: remoteVehACSmartControl
    {"acCtrlValue":"OFF","acCtrlType":"frtACSw","acCountdownTimer":"15"}

★★ 类型陷阱（实测踩过）:
  acCtrlTemp 必须是 **Number**（26 或 26.0），传字符串 "26" 会被服务端拒绝。
  而 acCtrlValue / acCtrlType / acCountdownTimer 必须是 **String**。
  acCtrlType: frtACSw（前排空调开关）/ frtACAUTOSw（自动）均可。

状态读取: VSS 实时信号（Vehicle.Cabin.AC.*）
  ac_on        ← Vehicle.Cabin.AC.ExSpeedStatus（风速非 0 判为开启）
  ac_set_temp  ← Vehicle.Cabin.AC.SetTemp
  inside_temp  ← Vehicle.Cabin.AC.FrtACIncarTemp
  ac_defrost   ← Vehicle.Cabin.AC.DefrostModeStatus

⚠️ 车控会真实作用于车辆。
"""

from __future__ import annotations

import logging
from typing import Any

from homeassistant.components.climate import (
    ClimateEntity,
    ClimateEntityFeature,
    HVACMode,
)
from homeassistant.config_entries import ConfigEntry
from homeassistant.const import ATTR_TEMPERATURE, UnitOfTemperature
from homeassistant.core import HomeAssistant
from homeassistant.helpers.device_registry import DeviceInfo
from homeassistant.helpers.entity_platform import AddEntitiesCallback
from homeassistant.helpers.update_coordinator import CoordinatorEntity

from .const import CONF_VIN, DOMAIN, LOGGER_NAME
from .gate import require_control
from .entity_helper import route_id_of_vin
from .flag_values import as_flag, coerce_flag_number, signal_seconds
from .device import build_device_info


# --------------------------------------------------------------------------
# 空调开关 / 风速读法（自检第 55 轮）
# --------------------------------------------------------------------------
def _ac_on_state(val: Any) -> bool | None:
    """`ac_on`（Vehicle.Cabin.AC.FOffStatus）的读法：True=运行 / False=停止 / None=认不出。

    ★ 2026-12-27：`_ac_running` 的兜底分支原是
      `str(val).strip().upper() not in ("0", "OFF", "FALSE")` —— **非空即真**：
      空串（信号在但值为空）、`"N/A"`、`"--"`、`"unknown"` 全部被读成「运行中」。
      这类占位串在服务端确有先例（第 40 轮冰箱能力就撞过 `"N/A"` → 当成「有冰箱」）。
      后果：空调在**没有任何可信信号**时显示「制冷/制热」；`async_set_temperature`
      也会据此认为「空调在跑」而真下发命令。
      数字路径的 `int(float(val)) == 1` 另把 `2` 直接判成「停止」，同样是猜。

    统一走 `coerce_flag_number`：1 → 运行、0 → 停止，其它数字（含 2）与认不出的
    串 → None（交调用方按「未知」处理；空串另按「没上报」而不是「假」）。
    """
    if val is None:
        return None
    if isinstance(val, str) and not val.strip():
        return None
    num = coerce_flag_number(val)
    if num is None:
        return None
    if num == 1:
        return True
    if num == 0:
        return False
    return None


def _fan_speed_running(val: Any) -> bool | None:
    """风速档位的读法：>0 → 运行；0 → 停止；认不出 → None（别猜）。

    与 `_ac_on_state` 的区别只是「非零即运行」—— 风速是 1/2/3 档而不是 0/1 开关。
    """
    if val is None:
        return None
    if isinstance(val, str) and not val.strip():
        return None
    num = coerce_flag_number(val)
    if num is None:
        return None
    return num > 0


_LOGGER = logging.getLogger(LOGGER_NAME)

CMD_AC = "remoteVehACSmartControl"

MIN_TEMP = 16
MAX_TEMP = 30
DEFAULT_TEMP = 26

# ★ 2026-09-24 乐观更新有效期（秒）
#   依据：HA 轮询间隔 DEFAULT_SCAN_INTERVAL_SECONDS = 60 秒
#   取 2.5 倍轮询周期 = 150 秒 → 保证至少 2 次轮询机会让 VSS 追上
#   （过短：VSS 还没更新乐观值就失效 → 显示回退；
#     过长：服务端真实变化被掩盖过久）
OPTIMISTIC_TTL = 150.0
TARGET_STEP = 1.0
# 空调运行倒计时（分钟，字符串）
AC_COUNTDOWN = "15"

# 空调控制类型
AC_TYPE_FRONT = "frtACSw"          # 前排空调开关（实测可用）
AC_TYPE_AUTO = "frtACAUTOSw"       # 前排自动空调（实测亦可）

# 状态 VSS key
KEY_AC_ON = "ac_on"                # ★ 空调真实开关信号（Vehicle.Cabin.AC.FOffStatus）
KEY_FAN_SPEED = "ac_fan_speed"     # 语义实为"快冷快热"（getNeedRapidCoolheat）
KEY_SET_TEMP = "ac_set_temp"
KEY_INSIDE_TEMP = "inside_temp"
KEY_DEFROST = "ac_defrost"


async def async_setup_entry(
    hass: HomeAssistant,
    config_entry: ConfigEntry,
    async_add_entities: AddEntitiesCallback,
) -> None:
    data = hass.data[DOMAIN][config_entry.entry_id]
    coordinator, li_api = data["coordinator"], data.get("li_api")
    vin = config_entry.data.get(CONF_VIN) or ""
    identifiers = {(DOMAIN, vin)} if vin else {(DOMAIN, config_entry.entry_id)}
    # ★ 名字全取自服务端（vehicleNickname / spu），不硬编码车型
    _d = hass.data[DOMAIN][config_entry.entry_id]
    device_info = build_device_info(
        _d.get("coordinator"), config_entry, _d.get("li_api"),
        ability=_d.get("ability"),
    )
    if li_api is None:
        _LOGGER.warning("无密码登录凭据，跳过 climate 实体")
        return
    from .fridge import FridgeClimate, fridge_capability

    entities = [LiCarClimate(coordinator, li_api, device_info, vin)]
    capability = fridge_capability(coordinator, li_api)
    if capability:
        entities.append(FridgeClimate(coordinator, li_api, device_info, vin, capability=capability))
    async_add_entities(entities)


class LiCarClimate(CoordinatorEntity, ClimateEntity):
    """理想汽车前排空调."""

    _attr_has_entity_name = True
    _attr_name = "空调"
    _attr_icon = "mdi:air-conditioner"
    # ★ 温度单位属性名分两个时期（见类体下方的兼容块），此处不写死
    _attr_min_temp = MIN_TEMP
    _attr_max_temp = MAX_TEMP
    _attr_target_temperature_step = TARGET_STEP
    _attr_hvac_modes = [HVACMode.OFF, HVACMode.COOL, HVACMode.HEAT, HVACMode.AUTO]
    _attr_supported_features = (
        ClimateEntityFeature.TARGET_TEMPERATURE
        | ClimateEntityFeature.TURN_ON
        | ClimateEntityFeature.TURN_OFF
    )

    def __init__(self, coordinator, li_api, device_info, vin: str) -> None:
        super().__init__(coordinator)
        self._api = li_api
        self._rid = route_id_of_vin(vin)

        self._attr_unique_id = f"{DOMAIN}_{self._rid}_climate_front"
        self._attr_device_info = device_info
        # 本地乐观状态: 车控下发后 VSS 可能延迟数十秒才刷新
        self._optimistic_on: bool | None = None
        self._optimistic_mode: HVACMode | None = None
        self._optimistic_temp: float | None = None
        self._optimistic_until: float = 0.0
        self._last_result: dict | None = None

    # ---------- 状态读取 ----------

    def _sig(self, key: str) -> Any:
        sig = (self.coordinator.data or {}).get("vss", {}).get(key)
        return None if not sig else sig.get("value")

    def _ac_running(self) -> bool | None:
        """空调是否运行。

        ★ 2026-09-23 修复：改用 Vehicle.Cabin.AC.FOffStatus（App 官方信号）
          App 源码（LiMeshPathHelper）里 LXVehicleInfoKeyAC → FOffStatus，
          XAcDataHandle 逻辑：FOffStatus==1 → setACSwitch(true)。
          实测：开空调=1，关=0，且时间戳随操作实时更新。

        旧实现用 ExSpeedStatus（风速），但远程开空调时该信号不上报（恒为 0），
        导致"实际已开启但 HA 显示关闭"。
        """
        val = self._sig(KEY_AC_ON)
        if val is not None:
            state = _ac_on_state(val)
            if state is not None:
                return state
            # ★ 自检第 55 轮：认不出的值（"N/A" / 空串 / 2）不再猜「在运行」，
            #   改看风速 —— 与「无信号」同口径。
        # 回退：用风速推断（旧逻辑）
        val = self._sig(KEY_FAN_SPEED)
        if val is None:
            return None
        return _fan_speed_running(val)

    def _optimistic_switch(self) -> bool | None:
        """乐观开关值（带 TTL）。过期即作废，把决定权交回 VSS。

        ★ 2026-12-26（自检第 38 轮）：`hvac_mode` 原先直接读
          `if self._optimistic_on is False`，**不看 `_optimistic_until`** ——
          一旦从 HA 关过空调，`_optimistic_on` 就钉死在 False，全库只有
          `_dispatch` 的失败分支会清它。于是命令被车端忽略、或随后在车机 /
          App 里把空调打开，HA 仍永久显示「关闭」；`async_set_temperature`
          也据此静默不下发（点了没反应）。同模块的 `_optimistic_temp`
          和 cover / switch 的乐观布尔都按 TTL 失效，这里补齐。
        """
        if self._optimistic_on is None:
            return None
        import time as _t

        if _t.monotonic() < self._optimistic_until:
            return self._optimistic_on
        self._optimistic_on = None
        self._optimistic_mode = None
        return None

    @property
    def hvac_mode(self) -> HVACMode | None:
        """当前模式: 关闭 / 制冷 / 制热 / 自动.

        车辆未上报明确模式时: 若空调运行且车内温度高于设定温度 → 制冷, 否则制热。
        """
        if self._optimistic_switch() is False:
            return HVACMode.OFF
        running = self._ac_running()
        if running is None:
            return self._optimistic_mode or HVACMode.OFF
        if not running:
            return HVACMode.OFF
        # 运行中: 优先用上次下发的模式, 否则按温差推断
        if self._optimistic_mode and self._optimistic_mode != HVACMode.OFF:
            return self._optimistic_mode
        inside, target = self._sig(KEY_INSIDE_TEMP), self._read_target_temperature()
        try:
            if inside is not None and target is not None:
                return (HVACMode.COOL if float(inside) > float(target)
                        else HVACMode.HEAT)
        except (TypeError, ValueError):
            pass
        return HVACMode.COOL

    def _read_current_temperature(self) -> float | None:
        """车内温度."""
        val = self._sig(KEY_INSIDE_TEMP)
        try:
            return float(val)
        except (TypeError, ValueError):
            return None

    def _read_target_temperature(self) -> float | None:
        """设定温度.

        ★ 2026-09-24 修复：乐观更新带 TTL
          （原先"VSS 优先"，设置后立刻被旧值覆盖）
        """
        import time as _t

        vss_t: float | None = None
        try:
            t = float(self._sig(KEY_SET_TEMP))
            if MIN_TEMP <= t <= MAX_TEMP:
                vss_t = t
        except (TypeError, ValueError):
            pass

        if self._optimistic_temp is not None:
            if _t.monotonic() < self._optimistic_until:
                if vss_t is None or abs(vss_t - self._optimistic_temp) > 0.1:
                    return self._optimistic_temp
            self._optimistic_temp = None

        return vss_t if vss_t is not None else DEFAULT_TEMP

    # ★ 兼容两个时期，按基类能力判断而不是解析 HA 版本号：
    #   HA 2026.11+ 只读 native_*，旧名会触发弃用告警；
    #   ≤2026.10 只读旧名，若只提供 native_* 则温度恒为 None（hacs.json 仍声明 2024.1+）。
    if hasattr(ClimateEntity, "native_current_temperature"):
        native_current_temperature = property(_read_current_temperature)
        native_target_temperature = property(_read_target_temperature)
        _attr_native_temperature_unit = UnitOfTemperature.CELSIUS
    else:
        current_temperature = property(_read_current_temperature)
        target_temperature = property(_read_target_temperature)
        _attr_temperature_unit = UnitOfTemperature.CELSIUS

    @property
    def extra_state_attributes(self) -> dict:
        attrs: dict = {
            "countdown_minutes": AC_COUNTDOWN,
            "ac_ctrl_type": AC_TYPE_FRONT,
        }
        defrost = self._sig(KEY_DEFROST)
        if defrost is not None:
            # ★ 2026-12-26（自检第 32 轮）：原写法是直接把原始值丢给 bool() 真值判断
            #   —— 服务端把车端数值当字符串回来（"0"/"1"，偶发 "0.0"），
            #   而**任何非空字符串都是真**：除霜关闭时上报 "0" 也显示「除霜中」。
            #   与 `_ac_running` / `binary_sensor.is_on` 统一走归一表；
            #   认不出（中文状态串等）就不写这个属性，不凭「非空即真」猜。
            flag = as_flag(defrost)
            if flag is not None:
                attrs["defrost"] = flag
        fan = self._sig(KEY_FAN_SPEED)
        if fan is not None:
            attrs["fan_speed"] = fan
        if self._last_result is not None:
            attrs["last_command_result"] = self._last_result
        return attrs

    # ---------- 控制 ----------

    @require_control
    async def async_set_hvac_mode(self, hvac_mode: HVACMode) -> None:
        if hvac_mode == HVACMode.OFF:
            await self.async_turn_off()
            return
        # 开空调 + 设定温度一并下发
        temp = self._read_target_temperature() or DEFAULT_TEMP
        await self._send_ac_on(float(temp), mode=hvac_mode)

    @require_control
    async def async_turn_on(self, **kwargs: Any) -> None:
        temp = kwargs.get(ATTR_TEMPERATURE)
        await self._send_ac_on(float(temp) if temp is not None else (self._read_target_temperature() or DEFAULT_TEMP))

    @require_control
    async def async_turn_off(self, **kwargs: Any) -> None:
        cmd_data = {
            "acCtrlValue": "OFF",
            "acCtrlType": AC_TYPE_FRONT,
            "acCountdownTimer": AC_COUNTDOWN,
        }
        await self._dispatch(cmd_data)
        self._optimistic_on = False
        self._optimistic_mode = HVACMode.OFF
        import time as _t1
        self._optimistic_until = _t1.monotonic() + OPTIMISTIC_TTL

    @require_control
    async def async_set_temperature(self, **kwargs: Any) -> None:
        """调温: 若空调已开则仅改温度, 未开则一并开机."""
        temp = kwargs.get(ATTR_TEMPERATURE)
        if temp is None:
            return
        temp = max(MIN_TEMP, min(MAX_TEMP, float(temp)))
        # ★ 第 38 轮：先结算乐观开关（顺带清掉过期值），再动 _optimistic_until ——
        #   否则下面刷新时间戳会给早已过期的「乐观关闭」续命。
        optimistic_off = self._optimistic_switch() is False
        if self._uses_limesh_ac():
            await self._dispatch({
                "acCtrlType": "setACTemp",
                "acCtrlValue": "OFF",
                "acCountdownTimer": 30,
                "acCtrlTemp": _temp_as_number(temp),
            })
            # ★ 2026-12-23：与 HTTP 路径一致，给乐观温度（立刻在 UI 显示新设定，
            #   VSS 回来后自动让位）。之前 mesh 分支没设 → 设完要等 ~60s 轮询才变。
            self._optimistic_temp = temp
            import time as _t4
            self._optimistic_until = _t4.monotonic() + OPTIMISTIC_TTL
            self.async_write_ha_state()
            return
        self._optimistic_temp = temp
        import time as _t2
        self._optimistic_until = _t2.monotonic() + OPTIMISTIC_TTL
        running = self._ac_running()
        if optimistic_off or running is False:
            # 空调当前关闭 → 只记录温度, 等用户开机时下发
            self.async_write_ha_state()
            return
        await self._send_ac_on(temp, mode=self._optimistic_mode)

    def _uses_limesh_ac(self) -> bool:
        """是否走 8797 的 LiMesh 空调参数（frtACAUTOSw / setACTemp）。

        条件同 li_api 的 mesh 全走判据（hmi_platform == "1" 且启用 LiMesh）。
        """
        if not self._api.mesh_enabled:
            return False
        check = getattr(self._api, "mesh_all_commands", None) or getattr(
            self._api, "_mesh_all_commands", None)
        return bool(check()) if callable(check) else False

    async def _send_ac_on(self, temp: float, mode: HVACMode | None = None) -> None:
        mesh = self._uses_limesh_ac()
        cmd_data = {
            "acCtrlValue": "ON",
            "acCtrlType": "frtACAUTOSw" if mesh else AC_TYPE_FRONT,
            "acCountdownTimer": 30 if mesh else AC_COUNTDOWN,
            # ★ 必须是 Number, 不能 str()
            "acCtrlTemp": _temp_as_number(temp),
        }
        await self._dispatch(cmd_data)
        self._optimistic_on = True
        self._optimistic_mode = mode if mode not in (None, HVACMode.OFF) else HVACMode.COOL
        self._optimistic_temp = temp
        import time as _t3
        self._optimistic_until = _t3.monotonic() + OPTIMISTIC_TTL

    async def _dispatch(self, cmd_data: dict) -> None:
        from .li_api import LiCommandError, label_command_error

        before = self._ac_switch_sample()
        try:
            res = await self.hass.async_add_executor_job(
                self._api.send_command, CMD_AC, cmd_data)
            self._last_result = res
            _LOGGER.info("空调控制 %s 已执行: %s", cmd_data, res)
        except Exception as err:  # noqa: BLE001
            # ★ 2026-12-23：「已提交但回执未知」用结构化标志（err.submitted is True）
            #   判断，不再依赖 message 字符串（文案一改就会静默失效）。
            _submitted_unknown = (
                isinstance(err, LiCommandError)
                and getattr(err, "submitted", None) is True
            )
            if (
                _submitted_unknown
                and cmd_data["acCtrlType"] in (AC_TYPE_FRONT, "frtACAUTOSw")
                and await self._confirm_ac_switch(before, cmd_data["acCtrlValue"] == "ON")
            ):
                self._last_result = {"ok": True, "msg": "车辆状态回读已确认"}
                self.async_write_ha_state()
                return
            _LOGGER.error("空调控制 %s 失败: %s", cmd_data, err)
            # 下发失败 → 回滚乐观状态, 避免 UI 显示假成功
            self._optimistic_on = None
            self._optimistic_mode = None
            # ★ 2026-12-26：乐观温度也要清。async_set_temperature 是**先**写
            #   乐观温度再下发（「空调当前关着」那条分支本来就只记录不外发），
            #   这里不清就会出现「命令失败 + UI 仍显示新设定温度 150 秒」。
            self._optimistic_temp = None
            self._optimistic_until = 0.0
            # ★ 2026-10-12：补上「是哪个部件」（见 li_api.label_command_error）
            raise label_command_error(getattr(self, "_attr_name", None) or "空调控制", err) from err
        self.async_write_ha_state()
        await self.coordinator.async_request_refresh()

    def _ac_switch_sample(self) -> tuple[bool | None, object]:
        """读 `ac_on` 的 (开关语义, 原始 ts)。

        ★ 2026-12-27（自检第 61 轮）：这里原先自带**第二份白名单**
          `value in ("1", "1.0", "ON", "TRUE")` —— 与 `_ac_running` 用的
          `_ac_on_state` 同一语义的两份实现，形态覆盖已经分叉（`"1.00"`、
          `"01"` 一类文本浮点在读侧判「运行」，在这里却读不出）：
          回读确认拿不到 before 状态 → 明明执行了也报「空调控制失败」。
          改调 `_ac_on_state`（唯一实现）；`vss` 里该键不是 dict 时按「没有信号」，
          不做 `.get` 猜（否则一串 str 进来直接 AttributeError）。
        """
        signal = ((self.coordinator.data or {}).get("vss") or {}).get(KEY_AC_ON)
        if not isinstance(signal, dict):
            return None, ""
        return _ac_on_state(signal.get("value")), signal.get("ts")

    async def _confirm_ac_switch(
        self, before: tuple[bool | None, object], expected: bool
    ) -> bool:
        """回读 VSS：仅当开关状态从「相反」翻到「预期」且时间戳**确实更新**才确认。

        before = 发命令前的 (状态, ts)。状态未知（None）或 ts 不是可信时间戳
        → 不确认，避免把「本来就是这样」或「从未上报（ts=0）」误判成命令生效。

        ★ 2026-12-27（自检第 61 轮）：时间戳比较原先是**原始串** `timestamp > before_ts`：

          · M 系 ts 是 epoch 数字串（秒 / 毫秒都可能）——位数不同时字典序完全
            不等于时间序：同一时刻 `"1735678800000"` > `"1735678800"` 恒真 ⇒
            同一帧都能被当成「更新了」→ 假确认成功；
          · X 系 ts 是本地时间文本，字典序恰好对，但无任何校验；
          · before_ts 为 `"0"`（从未上报）时是真值字符串，`not before_ts` 拦不住，
            于是不可信基线也能确认成功。

          改走 `signal_seconds()`：两端都归一成 Unix 秒再比，任一端认不出
          （`"0"`/空串/非时间串/None）一律按「无法证明已更新」不确认。
        """
        before_state, before_ts = before
        before_at = signal_seconds(before_ts)
        if before_state is None or before_state == expected or before_at is None:
            return False
        try:
            await self.coordinator.async_request_refresh()
        except Exception:  # noqa: BLE001
            _LOGGER.debug("空调回执未确认，状态回读异常", exc_info=True)
            return False
        state, timestamp = self._ac_switch_sample()
        after_at = signal_seconds(timestamp)
        return (self.coordinator.last_update_success
                and state is expected
                and after_at is not None
                and after_at > before_at)


def _temp_as_number(temp: float) -> int | float:
    """acCtrlTemp 序列化为 Number（整数优先）. 见模块 docstring 类型陷阱."""
    f = float(temp)
    return int(f) if f.is_integer() else round(f, 1)
