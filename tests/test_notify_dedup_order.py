"""服务器通知去重表的裁剪顺序（自检第 25 轮）。

`_NotifyPoller` 用 `_seen` 记已见过的 requestId，避免同一条通知被重复抛成
HA 事件。表有上限 `MAX_SEEN`。原实现用 `set`，裁剪写的是：

    self._seen = set(list(self._seen)[-MAX_SEEN:])

而 `set` 无序 —— `list(set)` 的顺序由字符串 hash 决定，与插入顺序无关。
于是「保留最后 N 个」实际是「随机丢掉若干 id」。被丢掉的那个若仍在服务端
当前分页窗口里（`get_notifications(page=1, size=20)` 只返回最新 20 条），
下一轮拉取就会被当「新通知」再触发一次事件；加回来又超上限 → 再随机丢 →
同一条告警可能被反复推送。用户拿这个事件写自动化（喇叭/推送），
表现就是「重复报警」。

本轮改用 dict（Python 3.7+ 保证插入顺序）当有序集合，裁剪从最旧的一端挤，
并显式保护本批刚添加的 id。
"""

from __future__ import annotations

import importlib.util
import sys
import types
from pathlib import Path

import pytest

_INTEG = Path(__file__).resolve().parent.parent / "custom_components" / "lixiang_auto"


def _install_ha_stubs() -> None:
    ha = types.ModuleType("homeassistant")
    if not hasattr(ha, "__path__"):
        ha.__path__ = []  # type: ignore[attr-defined]
    sys.modules["homeassistant"] = ha

    def _sub(name: str, **attrs):
        m = sys.modules.get(name) or types.ModuleType(name)
        for k, v in attrs.items():
            setattr(m, k, v)
        sys.modules[name] = m
        return m

    class _Base:
        def __init__(self, *a, **k):
            pass

    class _NotifyEntity(_Base):
        pass

    _sub("homeassistant.core", HomeAssistant=_Base, callback=lambda f: f)
    _sub("homeassistant.const", PERCENTAGE="%")
    _sub("homeassistant.config_entries", ConfigEntry=_Base)
    _sub("homeassistant.exceptions", HomeAssistantError=Exception)
    _sub("homeassistant.components", **{})
    _sub("homeassistant.components.notify", NotifyEntity=_NotifyEntity)
    _sub("homeassistant.helpers", **{})
    _sub("homeassistant.helpers.device_registry", DeviceInfo=dict)
    _sub("homeassistant.helpers.entity_platform", AddEntitiesCallback=object)
    _sub("homeassistant.helpers.event", async_track_time_interval=lambda *a, **k: (lambda: None))
    _sub("homeassistant.helpers.entity", Entity=_Base)
    _sub("homeassistant.helpers.update_coordinator", CoordinatorEntity=_Base)


def _load(name: str, path: Path):
    """加载模块；同包的 const / entity_helper / device 用桩顶掉。

    `device.py` 自身依赖更多 HA 组件，这里只需要 notify 顶层导入的三个符号，
    用最小桩即可，避免为一个纯逻辑模块拉起整棵依赖。
    """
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
        mod = sys.modules.get(f"lixiang_auto.{sub}") or types.ModuleType(f"lixiang_auto.{sub}")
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
        # pages: 依次返回的列表（每项 = 一次拉取的结果）
        self._pages = list(pages)
        self.calls = 0

    def get_notifications(self, page, size, ch):
        self.calls += 1
        return self._pages.pop(0) if self._pages else []


def _page(n: int, start: int = 1):
    return [
        {"requestId": f"req-{i:04d}", "title": "充电完成",
         "summary": "充电已完成", "category": "vehicle"}
        for i in range(start, start + n)
    ]


def _poller(notify_mod, api):
    p = notify_mod._NotifyPoller(_FakeHass(), api, "entry1", coordinator=None)
    p._first_run = False          # 跳过首轮「只记录不触发」
    return p


def test_seen_is_insertion_ordered(notify_mod):
    """_seen 必须是保序的 dict —— 裁剪才有可能「从旧到新」。"""
    p = notify_mod._NotifyPoller(_FakeHass(), _FakeApi([]), "entry1")
    assert isinstance(p._seen, dict)
    for rid in ("c", "a", "b"):
        p._remember(rid)
    assert list(p._seen) == ["c", "a", "b"]


def test_trim_drops_oldest_keeps_newest(notify_mod, monkeypatch):
    monkeypatch.setattr(notify_mod, "MAX_SEEN", 5)
    p = notify_mod._NotifyPoller(_FakeHass(), _FakeApi([]), "entry1")
    for i in range(1, 9):
        p._remember(f"id-{i}")
    p._trim_seen()
    assert list(p._seen) == [f"id-{i}" for i in range(4, 9)]


def test_trim_never_drops_current_batch(notify_mod, monkeypatch):
    """上限比单批还小时，宁可超限也不能丢掉刚看到的 id（否则立刻重复推送）。"""
    monkeypatch.setattr(notify_mod, "MAX_SEEN", 2)
    p = notify_mod._NotifyPoller(_FakeHass(), _FakeApi([]), "entry1")
    for i in range(1, 6):
        p._remember(f"id-{i}")
    p._trim_seen(("id-4", "id-5"))
    assert set(p._seen) == {"id-4", "id-5"}
    assert len(p._seen) == 2

    # 单批比上限还大：只保留本批，绝不为凑数丢掉本批
    p = notify_mod._NotifyPoller(_FakeHass(), _FakeApi([]), "entry1")
    batch = tuple(f"b-{i}" for i in range(4))
    for rid in batch:
        p._remember(rid)
    p._trim_seen(batch)
    assert set(p._seen) == set(batch)


def test_trim_noop_when_under_limit(notify_mod, monkeypatch):
    monkeypatch.setattr(notify_mod, "MAX_SEEN", 10)
    p = notify_mod._NotifyPoller(_FakeHass(), _FakeApi([]), "entry1")
    for i in range(3):
        p._remember(f"id-{i}")
    p._trim_seen()
    assert list(p._seen) == [f"id-{i}" for i in range(3)]


@pytest.mark.asyncio
async def test_rolling_window_no_duplicate_events(notify_mod):
    """回归：500 条以上的「滚动窗口」里，同一条通知只能推一次。

    服务端 `get_notifications(page=1, size=20)` 只返回最新 20 条 —— 模拟
    每条新通知入窗、最旧的出窗。到 500 条上限后每轮都会触发裁剪：
    原实现随机丢 id（丢掉的若还在窗口内，下一轮就再推一次）；新实现
    只丢最旧的那个（早已出窗，不可能再被返回）。
    """
    ids = [f"req-{i:04d}" for i in range(1, 701)]
    api = _FakeApi([
        [{"requestId": rid, "title": "充电完成", "summary": "s",
          "category": "vehicle"} for rid in ids[max(0, j - 19):j]]
        for j in range(1, len(ids) + 1)
    ])
    p = _poller(notify_mod, api)

    for _ in range(len(ids)):
        await p._async_poll(None)

    fired = [d["requestId"] for _, d in p._hass.bus.events]
    assert len(fired) == len(ids)          # 每条只推一次
    assert fired == ids                    # 顺序也一致
    assert len(set(fired)) == len(ids)
