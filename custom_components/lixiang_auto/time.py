"""理想汽车时间设置实体（time 平台）.

★ 2026-09-24 新增（用户反馈"开始充电时间应该是时间设置"）：

  原先预约时间只有只读 sensor，无法设置。
  实际 App 里它们是【可设置的时间】：

    ReserveStartTime       → 充电开始时间（"23:00"）
    NewReserveFinishTime   → 充电结束时间（"08:00"）

★ 命令（App index.vehicle.js 实证）：
    cmdKey: remote_charge_control
    cmdData: {
      statusControlRequest: 255,
      controlType: '3',
      OrderChargingSwitch: "1"/"0",
      OrderChargingMode: `${mode}`,        ← 0=按时开始 1=按时结束 2=低价充电
      reserveStartTime: "HH:mm",
      NewReserveFinishTime: "HH:mm",
      isContinue: "0"/"1"
    }

★ App 的三种模式（从文案还原）：
    0 = 按时开始："{开始时间}开始充电，充到充电上限结束"
    1 = 按时结束："预估所需时长，在{结束时间}前完成充电"
    2 = 低价充电："{开始时间}开始充电，{结束时间}前结束"

  时间字段是【三个模式共用】的一组区间设置。
"""

from __future__ import annotations

import logging
from datetime import time as dt_time

from homeassistant.components.time import TimeEntity
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant
from homeassistant.helpers.device_registry import DeviceInfo
from homeassistant.helpers.entity_platform import AddEntitiesCallback
from homeassistant.helpers.update_coordinator import CoordinatorEntity

from .const import CONF_VIN, DOMAIN, LOGGER_NAME
from .entity_helper import route_id_of_vin
from .gate import require_control
from .device import build_device_info
from .li_api import job_channel_readonly_attrs

_LOGGER = logging.getLogger(LOGGER_NAME)

CMD_CHARGE = "remote_charge_control"

# 乐观更新有效期（秒）—— 与其他平台一致
OPTIMISTIC_TTL = 150.0

# (后缀, 名称, 图标, 状态信号 key, 命令字段名, 默认值)
TIME_ENTITIES = (
    ("charge_start_time", "充电开始时间", "mdi:clock-start",
     "scheduled_charge_start", "reserveStartTime", "23:00"),
    ("charge_end_time", "充电结束时间", "mdi:clock-end",
     "scheduled_charge_end", "NewReserveFinishTime", "08:00"),
)


def _parse_hhmm(raw) -> dt_time | None:
    """把 "23:00" / "23:00:00" 解析成 dt_time；失败返回 None."""
    if raw is None:
        return None
    s = str(raw).strip().strip('"')
    if not s:
        return None
    parts = s.split(":")
    try:
        hh = int(parts[0])
        mm = int(parts[1]) if len(parts) > 1 else 0
    except (ValueError, IndexError):
        return None
    if not (0 <= hh <= 23 and 0 <= mm <= 59):
        return None
    return dt_time(hour=hh, minute=mm)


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
        _LOGGER.warning("无密码登录凭据，跳过 time 实体")
        return

    async_add_entities([
        LiCarTime(coordinator, li_api, device_info, vin, *spec)
        for spec in TIME_ENTITIES
    ])


class LiCarTime(CoordinatorEntity, TimeEntity):
    """充电时间设置（开始 / 结束）."""

    _attr_has_entity_name = True

    def __init__(self, coordinator, li_api, device_info, vin: str,
                 suffix: str, name: str, icon: str,
                 state_key: str, cmd_field: str, default: str) -> None:
        super().__init__(coordinator)
        self._api = li_api
        self._rid = route_id_of_vin(vin)
        self._state_key = state_key
        self._cmd_field = cmd_field
        self._default = default
        self._attr_name = name
        self._attr_icon = icon
        self._attr_unique_id = f"{DOMAIN}_{self._rid}_time_{suffix}"
        self._attr_device_info = device_info
        self._optimistic: dt_time | None = None
        self._optimistic_until: float = 0.0
        self._last_result: dict | None = None

    # ---------- 状态读取 ----------

    def _vss_raw(self, key: str) -> str | None:
        sig = (self.coordinator.data or {}).get("vss", {}).get(key) or {}
        v = sig.get("value")
        return str(v) if v is not None else None

    @property
    def native_value(self) -> dt_time | None:
        """当前时间值（乐观更新带 TTL）."""
        import time as _t

        vss_time = _parse_hhmm(self._vss_raw(self._state_key))

        if self._optimistic is not None:
            if _t.monotonic() < self._optimistic_until:
                if vss_time is None or vss_time != self._optimistic:
                    return self._optimistic
            self._optimistic = None
            self._optimistic_until = 0.0

        return vss_time if vss_time is not None else _parse_hhmm(self._default)

    @property
    def extra_state_attributes(self) -> dict:
        attrs = {
            "cmd_key": CMD_CHARGE,
            "control_type": "3",
            "signal": self._state_key,
            "command_field": self._cmd_field,
            "note": "三个充电模式（按时开始/按时结束/低价充电）共用此时间区间",
        }
        # ★ 2026-09-28：走 JOB 通道 → 标注只读原因
        attrs.update(job_channel_readonly_attrs(CMD_CHARGE, self._api))
        if self._last_result is not None:
            attrs["last_command_result"] = self._last_result
        return attrs

    # ---------- 设置 ----------

    # ---------- 设置 ----------

    def _uses_rvc(self) -> bool:
        """本车是否走 M 系（理想ONE）的 send-command 通道.

        ★ 2026-12-26（自检第 10 轮）：M 系的车控 cmdKey 是另一套
          （``_M01_CMDKEY_MAP`` 把 ``remote_charge_control`` 映射成
          ``remote_charging_start`` 这个「开始充电」独立键），拿 X 系那套
          ``reserveStartTime/NewReserveFinishTime`` 报文去发，会被 M 系的
          「需要 cmdData 的键」白名单过滤掉 → **整段丢掉时间字段** —— 结果
          就是改个时间把车点着了。所以 M 系必须先分流到专属预约端点。
        """
        fn = getattr(self._api, "_use_send_command_channel", None)
        if fn is None:
            return False
        try:
            return bool(fn())
        except Exception:  # noqa: BLE001
            return False

    def _charge_window(self) -> tuple[str, str, str, str]:
        """读当前充电区间（开始/结束/模式/开关），任何一项缺失就拒绝下发.

        ★ 2026-12-26（自检第 10 轮）：原实现是
          ``start = self._vss_raw(...) or "23:00"`` 之类 —— 车况还没刷新到
          预约设置时，用户「只改开始时间」，整段报文却带着
          ``OrderChargingMode="2"（低价充电）`` + ``OrderChargingSwitch="1"（开启）``
          + ``isContinue="0"`` 一起写进服务端，用户的充电模式与连续性被顺手改掉。
          现在缺哪项就报哪项、不发送（``submitted=False``），与第 4/5 轮同一纪律。
        """
        missing = []
        start = self._vss_raw("scheduled_charge_start")
        end = self._vss_raw("scheduled_charge_end")
        mode = self._vss_raw("charge_order_mode")
        switch = self._vss_raw("scheduled_charge_switch")
        for label, val in (("开始时间", start), ("结束时间", end),
                           ("充电模式", mode), ("预约开关", switch)):
            if val is None:
                missing.append(label)
        if missing:
            from .li_api import LiCommandError

            raise LiCommandError(
                "未取到当前的充电设置（缺 %s）—— 车况还没刷新到预约充电，"
                "本次改时间已取消，避免把充电模式/预约开关一起写错；"
                "请等车况刷新后重试" % "、".join(missing),
                submitted=False,
            )
        return (str(start).strip('"'), str(end).strip('"'),
                str(mode).strip('"'), str(switch).strip('"'))

    def _record_success(self, res: dict, value: dt_time) -> None:
        """记下结果 + 起乐观更新（两条通道共用）."""
        import time as _t

        self._last_result = res
        self._optimistic = value
        self._optimistic_until = _t.monotonic() + OPTIMISTIC_TTL

    @require_control
    async def async_set_value(self, value: dt_time) -> None:
        """设置时间（连同当前模式一起下发，因为 App 是把它们打包发的）."""
        hhmm = f"{value.hour:02d}:{value.minute:02d}"

        if getattr(self._api, "mesh_enabled", False):
            from .mesh_settings import apply_setting

            await apply_setting(self, self._state_key, hhmm)
            return

        # ★ M 系（理想ONE）：走专属 appointment 同步端点。
        #   不能落到下面的 cmd/send —— 会被 cmdKey 映射折叠成「开始充电」。
        if self._uses_rvc():
            _kw = ({"start": hhmm} if self._cmd_field == "reserveStartTime"
                   else {"end": hhmm})
            try:
                res = await self.hass.async_add_executor_job(
                    lambda: self._api.set_charge_appointment_window(**_kw))
            except Exception as err:  # noqa: BLE001
                _LOGGER.error("充电时间设置失败（M 系预约端点）: %s", err)
                from .li_api import label_command_error as _label

                raise _label(getattr(self, "_attr_name", None) or "充电时间", err) from err
            self._record_success(res, value)
            _LOGGER.info("充电时间设置 %s=%s（M 系预约端点）", self._cmd_field, hhmm)
            self.async_write_ha_state()
            await self.coordinator.async_request_refresh()
            return

        # ★ 通道校验必须**先于**取值校验：X 系未启用 LiMesh 时这条命令静态
        #   已知不支持，先报「不支持」，不要被「配置不完整」抢掉（第 5 轮的教训）。
        from .li_api import ensure_job_channel_supported

        ensure_job_channel_supported(CMD_CHARGE)

        start, end, mode, switch = self._charge_window()

        # 用用户设置的值覆盖对应字段
        if self._cmd_field == "reserveStartTime":
            start = hhmm
        else:
            end = hhmm

        cmd_data = {
            "statusControlRequest": 255,
            "controlType": "3",
            "OrderChargingSwitch": "1" if switch in ("1", "True", "true") else "0",
            "OrderChargingMode": mode,
            "reserveStartTime": start,
            "NewReserveFinishTime": end,
            # ★ isContinue 不在这里凭空填 0：VSS 无可读的「连续充电」来源，
            #   与其猜，不如不带（带了 0 就是替车主改成「不连续」）。
        }

        try:
            res = await self.hass.async_add_executor_job(
                self._api.send_command, CMD_CHARGE, cmd_data)
            self._record_success(res, value)
            _LOGGER.info("充电时间设置 %s=%s（完整报文 %s）",
                         self._cmd_field, hhmm, cmd_data)
        except Exception as err:  # noqa: BLE001
            _LOGGER.error("充电时间设置失败: %s", err)
            # ★ 2026-10-12：补上「是哪个部件」（见 li_api.label_command_error）
            from .li_api import label_command_error as _label
            raise _label(getattr(self, "_attr_name", None) or "充电时间", err) from err

        self.async_write_ha_state()
        await self.coordinator.async_request_refresh()
