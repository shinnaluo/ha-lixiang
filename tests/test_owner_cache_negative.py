"""车主角色缓存：``None``（探测失败）也必须退避，否则失败时反而打得更猛。

背景
----
``_is_owner_account`` 是「车主专属功能」守卫（任务大师 / 充电记录）的共用
判定，每个轮询周期会被 ``_owner_only_skip`` 调用 2~3 次。

旧实现只在 ``owner is not None`` 时命中缓存：

```python
if owner is not None and (now - ts) < self._OWNER_TTL:
    return owner
```

返回 ``None`` 表示「取车辆列表失败、角色未知」。这个结果被写进
``_owner_cache``，但下一次调用看到 ``owner is None`` 又判定为未命中 →
**重新走 executor 打一次 get_vehicles**。

也就是说：服务端/网络好的时候 6 小时才探一次；一旦持续失败（正是该退避的
时候），每轮轮询都探 2~3 次，无限刷 HTTP + 刷日志。
"""
from __future__ import annotations

import asyncio
import importlib.util
import sys
import types
from pathlib import Path

_INTEG = Path(__file__).resolve().parent.parent / "custom_components" / "lixiang_auto"


def _install_ha_stubs() -> None:
    ha = types.ModuleType("homeassistant")
    sys.modules["homeassistant"] = ha

    def _sub(name: str, **attrs):
        m = types.ModuleType(name)
        for k, v in attrs.items():
            setattr(m, k, v)
        sys.modules[name] = m
        return m

    class _Base:
        def __init__(self, *a, **k):
            pass

    _sub("homeassistant.core", HomeAssistant=_Base, callback=lambda f: f)
    _sub("homeassistant.const", PERCENTAGE="%", UnitOfTemperature=types.SimpleNamespace())
    _sub("homeassistant.config_entries", ConfigEntry=_Base)
    _sub("homeassistant.exceptions", HomeAssistantError=Exception,
         ConfigEntryAuthFailed=type("AuthFailed", (Exception,), {}))
    for extra in ("homeassistant.helpers", "homeassistant.util", "homeassistant.util.dt"):
        _sub(extra)
    _sub("homeassistant.helpers.device_registry", DeviceInfo=_Base,
         async_get=lambda *a, **k: None)
    _sub("homeassistant.helpers.entity_platform", AddEntitiesCallback=_Base)
    _sub("homeassistant.helpers.entity", Entity=_Base)
    class _Coord(_Base):
        def __class_getitem__(cls, item):
            return cls

    _sub("homeassistant.helpers.update_coordinator", CoordinatorEntity=_Base,
         DataUpdateCoordinator=_Coord, UpdateFailed=Exception)
    _sub("homeassistant.helpers.aiohttp_client", async_get_clientsession=lambda *a, **k: None)
    _sub("homeassistant.helpers.storage", Store=_Base)
    _sub("homeassistant.helpers.event", async_track_time_interval=lambda *a, **k: None)


def _load_coordinator():
    _install_ha_stubs()
    pkg = types.ModuleType("lixiang_auto")
    pkg.__path__ = [str(_INTEG)]
    sys.modules.setdefault("lixiang_auto", pkg)
    spec = importlib.util.spec_from_file_location(
        "lixiang_auto.coordinator", _INTEG / "coordinator.py")
    mod = importlib.util.module_from_spec(spec)
    sys.modules["lixiang_auto.coordinator"] = mod
    spec.loader.exec_module(mod)
    return mod


def _make(mod, probe):
    """造一个只具备角色判定所需属性的 coordinator（不跑 __init__）。"""
    coord = object.__new__(mod.LiCarCoordinator)
    coord._owner_cache = None
    coord.li_api = object()
    coord.calls = 0

    async def _ex(fn, *a):
        coord.calls += 1
        return fn(*a)

    coord.hass = types.SimpleNamespace(async_add_executor_job=_ex)
    coord._is_owner_account_sync = probe
    return coord


def test_unknown_result_is_cached():
    """探测失败（None）后，短时间内不得重复探测。"""
    mod = _load_coordinator()
    coord = _make(mod, lambda: None)

    assert asyncio.run(coord._is_owner_account()) is None
    assert coord.calls == 1

    # 第二次、第三次都必须命中缓存（旧实现这里会变成 2 / 3）
    assert asyncio.run(coord._is_owner_account()) is None
    assert asyncio.run(coord._is_owner_account()) is None
    assert coord.calls == 1, "角色未知时未退避 —— 失败场景下每轮询都重打 HTTP"


def test_unknown_ttl_is_short_then_retries(monkeypatch):
    """None 的缓存必须很快失效（服务端恢复后能马上回到正常判定）。"""
    mod = _load_coordinator()
    coord = _make(mod, lambda: None)

    now_box = [1000.0]
    monkeypatch.setattr("time.monotonic", lambda: now_box[0])

    assert asyncio.run(coord._is_owner_account()) is None
    assert coord.calls == 1

    now_box[0] += coord._OWNER_UNKNOWN_TTL - 1
    assert asyncio.run(coord._is_owner_account()) is None
    assert coord.calls == 1, "未到未知 TTL 就重探了"

    now_box[0] += 2
    assert asyncio.run(coord._is_owner_account()) is None
    assert coord.calls == 2, "过了未知 TTL 仍不重探 → 恢复后永远卡在未知"


def test_known_owner_still_cached_long(monkeypatch):
    """真值仍按 6 小时缓存（本次改动不得把正常路径也降级成 5 分钟）。"""
    mod = _load_coordinator()
    coord = _make(mod, lambda: True)

    now_box = [1000.0]
    monkeypatch.setattr("time.monotonic", lambda: now_box[0])

    assert asyncio.run(coord._is_owner_account()) is True
    assert coord.calls == 1

    now_box[0] += coord._OWNER_UNKNOWN_TTL + 60      # 过了 5 分钟，未过 6 小时
    assert asyncio.run(coord._is_owner_account()) is True
    assert coord.calls == 1, "已知角色被 5 分钟 TTL 误伤"

    now_box[0] += coord._OWNER_TTL
    assert asyncio.run(coord._is_owner_account()) is True
    assert coord.calls == 2


def test_owner_only_skip_uses_cache_when_unknown():
    """守卫层实测：连续两次 _owner_only_skip 只探一次角色（Never 拦错车主）。"""
    mod = _load_coordinator()
    coord = _make(mod, lambda: None)
    coord._task_error = {}

    assert asyncio.run(coord._owner_only_skip("rid")) is False
    assert asyncio.run(coord._owner_only_skip("rid")) is False
    assert coord.calls == 1
