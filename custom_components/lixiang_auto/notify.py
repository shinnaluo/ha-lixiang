"""理想汽车 · 服务器通知（notify 平台 + 事件）

背景（2026-09-23 逆向）
--------------------
App 的通知来自服务器的 MMS 服务（阿里云推送下发）：
    GET /mms-api/v1-0/message?appId=chj_app_m01&channelType=1&pageSize=20&pageNumber=1
返回每条通知:
    {
      requestId, messageId, title, summary,
      category,     # 'vehicle' = 车辆通知（充电完成/电量不足告警...）
                    # 'notice'  = 系统通知
      tag: [...],   # 'sys_app_push_notice' 等
      status,       # 0 = 未读
      sendOn,       # 服务器发送时间（ms）
      action,       # JSON: {"router": "...", "type": 5}
    }
实测总数 2165 条，其中 category='vehicle' 含:
    "充电完成" / "电量不足告警" 等 ★

本模块
------
1. 提供 notify 实体（`notify.li_auto_l6_*`）用于手动发测试通知
2. 周期性拉取服务器通知，把【新的车辆通知（预警）】以 HA 事件形式抛出:
       event_type = "lixiang_auto_notification"
       data = {title, summary, category, tag, sendOn, requestId,
               messageId, status, action, sendBy,
               vin,              # ★ 本集成配置的车辆 VIN（真 VIN，可用于多车过滤）
               business_info}    # 服务端原始 businessInfo（业务参数，不是 VIN）
   用户可据此写 automation。
3. 记录已见 requestId，避免重复触发。
4. ★ 默认只推 category='vehicle'（真正的车辆预警）,
      过滤掉 category='notice'（含大量广告/营销推送）。

   ★ 2026-12-26（自检第 27 轮）：原来 payload 的 `vin` 塞的是
     `m.get("businessInfo")` —— 字段名与内容对不上（businessInfo 是服务端的
     业务参数，可能是 JSON/dict），用户按 `trigger.event.data.vin == '自己的VIN'`
     写多车自动化永远不成立；而集成明明有权威的 `config_entry.data[VIN]`。
     现在 `vin` 用配置的 VIN，businessInfo 单独以 `business_info` 透出。

   实测 category 分布（50 条样本）:
       vehicle: 25 条  → "充电完成" / "电量不足告警" 等 ✅ 预警
       notice:  25 条  → "新车上市" / "试驾邀请" / "代金券" 等 ⚠️ 多为广告
   其他字段（tag / action.messageType / action.type）无法区分广告。

用户自动化示例
--------------
    - alias: 理想车辆告警
      trigger:
        - platform: event
          event_type: lixiang_auto_notification
          event_data:
            category: vehicle
      action:
        - service: notify.mobile_app_xxx
          data:
            title: "{{ trigger.event.data.title }}"
            message: "{{ trigger.event.data.summary }}"
"""

from __future__ import annotations

import logging
from datetime import timedelta

from homeassistant.components.notify import NotifyEntity
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant
from homeassistant.helpers.device_registry import DeviceInfo
from homeassistant.helpers.entity_platform import AddEntitiesCallback
from homeassistant.helpers.event import async_track_time_interval

from .const import CONF_VIN, DOMAIN, LOGGER_NAME
from .entity_helper import notify_poll_enabled, route_id_of_vin
from .device import build_device_info

_LOGGER = logging.getLogger(LOGGER_NAME)

EVENT_NOTIFICATION = "lixiang_auto_notification"
POLL_INTERVAL = timedelta(seconds=60)     # 通知轮询间隔
#: ★ 2026-12-08：车辆离线（休眠）时的通知轮询间隔。
#:
#:   通知轮询是独立于协调器的第二条定时器，原来固定 60s —— 车辆停着一天
#:   也要打 1440 次 MMS 接口。车辆离线时没有任何实时事件可等，降到 5 分钟
#:   完全够用（通知是服务端排队的，晚几分钟拉不会丢，漏拉也不会重复推：
#:   requestId 去重表 _seen 保证同一条只触发一次）。
OFFLINE_POLL_INTERVAL = timedelta(seconds=300)
MAX_SEEN = 500                            # 已见 requestId 上限

# ★ 默认只推送【车辆通知（预警）】—— category='vehicle'
#   实测 notice 类里混了大量广告（新车上市/试驾邀请/代金券等），
#   因此默认过滤掉，避免 HA 通知被广告淹没。
#   如需接收全部通知，把此值设为 None。
DEFAULT_CATEGORIES: set[str] | None = {"vehicle"}

# vehicle 类通知的关键词（用于进一步识别真正的"预警"，可选）
VEHICLE_ALERT_KEYWORDS = (
    "告警", "异常", "故障", "警告", "不足", "失败",
    "碰撞", "位移", "震动", "被撬", "胎压", "低电量",
)


async def async_setup_entry(
    hass: HomeAssistant,
    config_entry: ConfigEntry,
    async_add_entities: AddEntitiesCallback,
) -> None:
    _LOGGER.debug("notify.async_setup_entry")
    data = hass.data[DOMAIN][config_entry.entry_id]
    coordinator = data.get("coordinator")
    li_api = data.get("li_api")
    vin = config_entry.data.get(CONF_VIN) or ""
    _LOGGER.debug("notify: li_api=%s vin=%s", bool(li_api), vin)
    identifiers = {(DOMAIN, vin)} if vin else {(DOMAIN, config_entry.entry_id)}
    # ★ 名字全取自服务端（vehicleNickname / spu），不硬编码车型
    device_info = build_device_info(
        coordinator, config_entry, li_api,
        ability=data.get("ability"),
    )
    if li_api is None:
        _LOGGER.warning("无密码登录凭据，跳过 notify 实体")
        return

    # ① 先启动通知轮询（不依赖实体创建）
    #   ★ 2026-12-08：可在选项里关掉（enable_notify_poll）—— 这是全集成里
    #     最密的一条独立定时器（在线 60s 一次），不用告警联动的用户关掉即可
    #     彻底省掉这批请求。关掉后连定时器都不创建，不是"空转"。
    # ★ 第 35 轮：原来 `bool(config_entry.options.get(CONF_ENABLE_NOTIFY_POLL, ...))`，
    #   「非空即真」—— 选项存字符串 "false"/"0" 时定时器照样起、仍按 60s 请求。
    _poll_on = notify_poll_enabled(config_entry)
    if _poll_on:
        session = _NotifyPoller(hass, li_api, config_entry.entry_id,
                                coordinator=coordinator, vin=vin)
        data["notify_poller"] = session
        session.start()
        _LOGGER.info("通知轮询已启动（间隔 %s）", POLL_INTERVAL)
    else:
        data.pop("notify_poller", None)
        _LOGGER.info("通知轮询已在选项中关闭（不再请求云端消息中心）")

    # ② 再创建实体
    entities = [LiCarNotifier(li_api, device_info, vin)]
    async_add_entities(entities)


class LiCarNotifier(NotifyEntity):
    """理想汽车通知实体（用于手动发通知 / 占位）。"""

    _attr_has_entity_name = True
    _attr_name = "通知"
    _attr_icon = "mdi:bell-ring"

    def __init__(self, li_api, device_info, vin: str) -> None:
        self._api = li_api
        self._rid = route_id_of_vin(vin)

        self._attr_unique_id = f"{DOMAIN}_{self._rid}_notify"
        self._attr_device_info = device_info

    async def async_send_message(self, message: str, title: str | None = None) -> None:
        """本地事件（理想服务器不支持发送，只用来产生事件）。"""
        self.hass.bus.async_fire(EVENT_NOTIFICATION, {
            "title": title or "理想汽车",
            "summary": message,
            "category": "local",
            "tag": [],
            "source": "manual",
        })
        _LOGGER.info("本地通知事件已发出: %s / %s", title, message)


class _NotifyPoller:
    """轮询服务器通知，抛 HA 事件。"""

    def __init__(self, hass: HomeAssistant, li_api, entry_id: str,
                 coordinator=None, vin: str = "") -> None:
        self._hass = hass
        self._api = li_api
        self._entry_id = entry_id
        self._coordinator = coordinator
        # ★ 2026-12-26（自检第 27 轮）：事件 payload 的 `vin` 用配置里的真 VIN
        #   （原先塞的是服务端 businessInfo，见模块 docstring）
        self._vin = vin or ""
        # ★ 2026-12-26（自检第 25 轮）：去重表原来用 set，裁剪时靠
        #   `list(_seen)[-MAX_SEEN:]` 取「最后 500 个」—— set 无序，
        #   `list(set)` 的顺序由字符串 hash 决定、与插入顺序无关，
        #   于是裁剪会【随机丢一个 id】。被丢掉的那个若还在服务端当前
        #   分页窗口内（接口只返回最新 20 条），下一轮就会被当「新通知」
        #   再触发一次事件；重新加回来又超上限 → 再随机丢 → 有可能
        #   每轮都重复推同一条（自动驾驶里的告警会被反复推送）。
        #   改用 dict（Python 3.7+ 保证插入顺序）当「有序集合」，
        #   裁剪时从最旧的一端挤出去，最近看到的 id 永远留着。
        self._seen: dict[str, None] = {}
        self._first_run = True
        self._unsub = None
        # ★ 2026-12-08：上次真正发起请求的时间（monotonic）——离线降频用
        self._last_poll: float = 0.0
        # ★ 2026-12-09：连续失败计数。服务端 5xx 时按指数退避，
        #   否则每 60 秒一条 warning，日志被刷满还白耗请求。
        self._fail_streak: int = 0

    def start(self) -> None:
        self._unsub = async_track_time_interval(
            self._hass, self._async_poll, POLL_INTERVAL)
        # 立即拉一次（只记录，不触发事件，避免重启后刷屏）
        self._hass.async_create_task(self._async_poll(None))

    def stop(self) -> None:
        """★ 取消定时器（修复：之前从未调用，重载后 poller 叠加）。

        __init__.py 的 async_unload_entry 会调用此方法。
        不解绑会导致：重载集成后每 60 秒重复请求 MMS API（加倍风控风险），
        且同一通知被多次触发事件。
        """
        if self._unsub is not None:
            self._unsub()
            self._unsub = None
            _LOGGER.debug("通知轮询已停止")

    # ---------- 去重表 ----------
    def _remember(self, rid: str) -> None:
        """记录一条已见 requestId（dict 保插入顺序，越靠前越旧）。"""
        self._seen[rid] = None

    def _trim_seen(self, keep: tuple[str, ...] = ()) -> None:
        """超上限时按【从旧到新】挤出，绝不丢弃本批刚看到的 id。

        `keep` 是本轮刚添加的 id（它们一定在末尾，正常不会被挤到；
        显式再挡一道，防 MAX_SEEN 被调到比单批还小的情况）。
        """
        excess = len(self._seen) - MAX_SEEN
        if excess <= 0:
            return
        keep_set = set(keep)
        for rid in list(self._seen.keys()):
            if excess <= 0:
                break
            if rid in keep_set:
                continue
            self._seen.pop(rid, None)
            excess -= 1

    async def _async_poll(self, _now) -> None:
        
        # ★ 2026-12-08：车辆离线时降频到 OFFLINE_POLL_INTERVAL。
        #   定时器仍按 60s 触发（便宜），但真正发请求要满足间隔。
        #   在线状态来自协调器的在线探测，未知（None）时按在线处理 —— 宁可多拉。
        import time as _t
        _nowm = _t.monotonic()
        try:
            _online = (self._coordinator.vehicle_online()
                       if self._coordinator is not None else None)
        except Exception:  # noqa: BLE001
            _online = None
        if _online is False and self._last_poll:
            if (_nowm - self._last_poll) < OFFLINE_POLL_INTERVAL.total_seconds():
                return
        # ★ 2026-12-09：失败退避——60s × 2^(n-1)，封顶 30 分钟。
        if self._fail_streak:
            _wait = min(POLL_INTERVAL.total_seconds() * (2 ** (self._fail_streak - 1)),
                        1800)
            if self._last_poll and (_nowm - self._last_poll) < _wait:
                return
        self._last_poll = _nowm

        try:
            msgs = await self._hass.async_add_executor_job(
                self._api.get_notifications, 1, 20, 1)
        except Exception as err:  # noqa: BLE001
            self._fail_streak = min(self._fail_streak + 1, 6)
            # 第一、二次 warn，之后降级为 debug（避免刷屏）
            if self._fail_streak <= 2:
                _LOGGER.warning("拉取服务器通知失败（连续 %d 次）: %s",
                                self._fail_streak, err)
            else:
                _LOGGER.debug("拉取服务器通知仍失败（连续 %d 次）: %s",
                              self._fail_streak, err)
            return

        if self._fail_streak:
            _LOGGER.info("通知拉取已恢复（此前连续失败 %d 次）", self._fail_streak)
            self._fail_streak = 0

        _LOGGER.debug("拉到 %d 条通知", len(msgs))
        new_items = []
        batch_ids: list[str] = []
        for m in msgs:
            rid = m.get("requestId") or m.get("messageId")
            if not rid or rid in self._seen:
                continue
            self._remember(rid)
            batch_ids.append(rid)
            new_items.append(m)

        # 裁剪 seen：只从最旧的一端挤（本批 id 受保护）
        self._trim_seen(tuple(batch_ids))

        if self._first_run:
            self._first_run = False
            _LOGGER.info("通知轮询已启动，首轮记录 %d 条（不触发事件）", len(new_items))
            return

        for m in new_items:
            # ★ 默认只推车辆通知（预警），过滤广告
            if DEFAULT_CATEGORIES is not None and \
                    m.get("category") not in DEFAULT_CATEGORIES:
                continue
            payload = {
                "requestId": m.get("requestId"),
                "messageId": m.get("messageId"),
                "title": m.get("title"),
                "summary": m.get("summary"),
                "category": m.get("category"),
                "tag": m.get("tag") or [],
                "status": m.get("status"),
                "sendOn": m.get("sendOn"),
                "action": m.get("action"),
                "sendBy": m.get("sendBy"),
                # ★ 2026-12-26（自检第 27 轮）：真 VIN 来自配置，businessInfo
                #   单独透出 —— 原来的 `"vin": m.get("businessInfo")` 让多车
                #   自动化按 VIN 过滤永远匹配不上。
                "vin": self._vin or None,
                "business_info": m.get("businessInfo") or None,
            }
            self._hass.bus.async_fire(EVENT_NOTIFICATION, payload)
            _LOGGER.info(
                "★ 新通知事件 [%s] %s | %s",
                payload["category"], payload["title"], payload["summary"])
