"""通知事件 payload 的字段契约（2026-12-26 自检第 27 轮）。

★ 背景（用户视角）：
  `_NotifyPoller._async_poll` 抛出的 `lixiang_auto_notification` 事件里：

      "vin": m.get("businessInfo") or None

  `businessInfo` 是服务端消息的业务参数（可能是 dict / JSON 串），不是 VIN。
  用户按模块 docstring 或字段名写多车自动化：

      event_data:
        vin: LSxxxxxxxxxxxxxxx

  永远匹配不上（我们甚至在有 businessInfo 时把 dict 塞进了 `vin`）。
  而集成明明持有权威 VIN —— `config_entry.data[CONF_VIN]`，poller 只是没接。

★ 本文件守的不变量：
  ① payload["vin"] 是配置里的真 VIN；没有配置时为 None（不塞假值）
  ② businessInfo 不丢，改以 business_info 单独透出（dict/JSON 原样）
  ③ 其余 payload 字段（requestId/messageId/title/summary/category/tag/
     status/sendOn/action/sendBy）保持原样，不因这次改动消失
  ④ 事件类型不变（用户已有自动化不能失效）
"""
from __future__ import annotations

import importlib.util
import sys
import types
from pathlib import Path

import pytest

_INTEG = (Path(__file__).resolve().parent.parent
          / "custom_components" / "lixiang_auto")


def _install_ha_stubs() -> None:
    sys.modules["homeassistant"] = types.ModuleType("homeassistant")

    def _sub(name: str, **attrs):
        m = types.ModuleType(name)
        for k, v in attrs.items():
            setattr(m, k, v)
        sys.modules[name] = m
        return m

    class _Base:
        def __init__(self, *a, **k):
            pass

    _sub("homeassistant.components")
    _sub("homeassistant.components.notify", NotifyEntity=_Base)
    _sub("homeassistant.config_entries", ConfigEntry=_Base)
    _sub("homeassistant.core", HomeAssistant=_Base, callback=lambda f: f)
    _sub("homeassistant.exceptions", HomeAssistantError=Exception)
    _sub("homeassistant.helpers")
    _sub("homeassistant.helpers.device_registry", DeviceInfo=_Base)
    _sub("homeassistant.helpers.entity_platform", AddEntitiesCallback=_Base)
    _sub("homeassistant.helpers.event",
         async_track_time_interval=lambda *a, **k: (lambda: None))
    _sub("homeassistant.helpers.entity", Entity=_Base)
    _sub("homeassistant.helpers.update_coordinator", CoordinatorEntity=_Base)


def _load(name: str, path: Path):
    _install_ha_stubs()
    pkg = sys.modules.get("lixiang_auto")
    if pkg is None:
        pkg = types.ModuleType("lixiang_auto")
        pkg.__path__ = [str(_INTEG)]
        sys.modules["lixiang_auto"] = pkg
    for sub, attrs in (
        ("const", {
            "CONF_VIN": "vin", "DOMAIN": "lixiang_auto",
            "LOGGER_NAME": "custom_components.lixiang_auto",
            "CONF_ENABLE_NOTIFY_POLL": "enable_notify_poll",
            "DEFAULT_ENABLE_NOTIFY_POLL": True,
        }),
        ("entity_helper", {"route_id_of_vin": lambda vin: "route1"}),
        ("device", {"build_device_info": lambda *a, **k: {}}),
    ):
        mod = sys.modules.get(f"lixiang_auto.{sub}") or types.ModuleType(
            f"lixiang_auto.{sub}")
        for k, v in attrs.items():
            setattr(mod, k, v)
        sys.modules[f"lixiang_auto.{sub}"] = mod
    mod_name = f"lixiang_auto.{name}"
    if mod_name in sys.modules:
        return sys.modules[mod_name]
    spec = importlib.util.spec_from_file_location(mod_name, path)
    mod = importlib.util.module_from_spec(spec)
    sys.modules[mod_name] = mod
    spec.loader.exec_module(mod)
    return mod


@pytest.fixture(scope="module")
def notify_mod():
    return _load("notify", _INTEG / "notify.py")


class _Bus:
    def __init__(self):
        self.events = []

    def async_fire(self, etype, data=None, **kw):
        self.events.append((etype, data))


class _FakeHass:
    def __init__(self):
        self.bus = _Bus()

    async def async_add_executor_job(self, func, *args):
        return func(*args)

    def async_create_task(self, coro):
        coro.close()


class _FakeApi:
    def __init__(self, pages):
        self._pages = list(pages)

    def get_notifications(self, page, size, ch):
        return self._pages.pop(0) if self._pages else []


VIN = "LSABCDEFG1234567"


def _msg(**kw):
    body = {"requestId": "req-0001", "messageId": "m-1",
            "title": "充电完成", "summary": "充电已完成",
            "category": "vehicle", "tag": ["sys_app_push_notice"],
            "status": 0, "sendOn": 1700000000000,
            "action": '{"router":"x","type":5}', "sendBy": "chj_app_m01"}
    body.update(kw)
    return body


def _poller(notify_mod, api, vin=VIN):
    p = notify_mod._NotifyPoller(_FakeHass(), api, "entry1",
                                 coordinator=None, vin=vin)
    p._first_run = False          # 跳过首轮「只记录不触发」
    return p


async def _poll_once(p, msgs):
    p._api = _FakeApi([msgs])
    await p._async_poll(None)


# ---------------------------------------------------------------------------
# ① vin 必须是真 VIN
# ---------------------------------------------------------------------------

@pytest.mark.asyncio
async def test_payload_vin_is_configured_vin(notify_mod):
    p = _poller(notify_mod, _FakeApi([]))
    await _poll_once(p, [_msg(businessInfo="biz-x")])
    etype, data = p._hass.bus.events[0]
    assert etype == "lixiang_auto_notification"
    assert data["vin"] == VIN


@pytest.mark.asyncio
async def test_payload_vin_is_none_without_config(notify_mod):
    """没配 VIN 时给 None，不塞 businessInfo 那种假值。"""
    p = _poller(notify_mod, _FakeApi([]), vin="")
    await _poll_once(p, [_msg(businessInfo={"carId": "x"})])
    _, data = p._hass.bus.events[0]
    assert data["vin"] is None
    assert data["business_info"] == {"carId": "x"}


# ---------------------------------------------------------------------------
# ② businessInfo 不丢，单独透出
# ---------------------------------------------------------------------------

@pytest.mark.asyncio
async def test_business_info_exposed_separately(notify_mod):
    p = _poller(notify_mod, _FakeApi([]))
    await _poll_once(p, [_msg(businessInfo="vin=LSX&type=charge")])
    _, data = p._hass.bus.events[0]
    assert data["business_info"] == "vin=LSX&type=charge"
    assert data["vin"] == VIN, "businessInfo 不能顶替 vin"


@pytest.mark.asyncio
async def test_missing_business_info_is_none(notify_mod):
    p = _poller(notify_mod, _FakeApi([]))
    await _poll_once(p, [_msg()])
    _, data = p._hass.bus.events[0]
    assert data["business_info"] is None
    assert data["vin"] == VIN


# ---------------------------------------------------------------------------
# ③ 其余字段保持原样（用户已有自动化不能因这次改动失效）
# ---------------------------------------------------------------------------

@pytest.mark.asyncio
async def test_other_payload_fields_unchanged(notify_mod):
    p = _poller(notify_mod, _FakeApi([]))
    await _poll_once(p, [_msg()])
    _, data = p._hass.bus.events[0]
    for key in ("requestId", "messageId", "title", "summary", "category",
                "tag", "status", "sendOn", "action", "sendBy"):
        assert key in data, f"payload 丢了 {key}"
    assert data["requestId"] == "req-0001"
    assert data["category"] == "vehicle"
    assert data["tag"] == ["sys_app_push_notice"]


@pytest.mark.asyncio
async def test_tag_defaults_to_empty_list(notify_mod):
    p = _poller(notify_mod, _FakeApi([]))
    await _poll_once(p, [_msg(tag=None)])
    _, data = p._hass.bus.events[0]
    assert data["tag"] == []


# ---------------------------------------------------------------------------
# ④ 源码级守卫：不要再用 businessInfo 冒充 vin
# ---------------------------------------------------------------------------

def _code_tokens(path: Path) -> list[tuple[int, str]]:
    """源码 token 序列（去掉注释），用于「代码位置」断言。

    注释里提到旧写法（"vin": m.get("businessInfo")）不算缺陷，
    所以必须按 token 比对，不能用整段字符串包含。
    """
    import tokenize
    out = []
    with path.open("rb") as fh:
        for tok in tokenize.tokenize(fh.readline):
            if tok.type in (tokenize.COMMENT, tokenize.ENCODING):
                continue
            out.append((tok.type, tok.string))
    return out


def _contains(tokens, pattern) -> bool:
    n = len(pattern)
    return any(tuple(tokens[i:i + n]) == tuple(pattern)
               for i in range(len(tokens) - n + 1))


def test_source_no_businessinfo_as_vin(notify_mod):
    import tokenize

    toks = _code_tokens(_INTEG / "notify.py")
    s, o, name = tokenize.STRING, tokenize.OP, tokenize.NAME
    # 旧写法：字典键 "vin" 的值来自 m.get("businessInfo")
    assert not _contains(toks, [
        (s, '"vin"'), (o, ":"), (name, "m"), (o, "."), (name, "get"),
        (o, "("), (s, '"businessInfo"'), (o, ")"),
    ]), "别再用 businessInfo 冒充 vin"
    # 新写法：vin 来自配置、business_info 单独透出
    assert _contains(toks, [
        (s, '"vin"'), (o, ":"), (name, "self"), (o, "."), (name, "_vin"),
    ])
    assert _contains(toks, [(s, '"business_info"')])
    # 装配处把配置的 VIN 交给 poller
    assert _contains(toks, [(name, "vin"), (o, "="), (name, "vin")])

