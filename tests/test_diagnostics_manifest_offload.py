"""diagnostics 的 manifest 读取必须在事件循环之外（executor）完成。

★ 背景（2026-12-26 第 8 轮）：
  diagnostics.py 里有注释写着「manifest.json 在模块导入时读一次并缓存，
  此前在事件循环里 open() 文件 → HA blocking-call 告警（实测）」，但 2026-10-10
  那次修只加了 `_MANIFEST_CACHE`：**首次**下载诊断仍然在事件循环里同步
  `open(manifest.json)` → HA 依旧会记一条
  「Detected blocking call to open inside the event loop」，
  既有守护测试 tests/test_blocking_and_derived_20261010.py 也只断言
  「代码里有 _MANIFEST_CACHE」，没断言 open 真的离开了循环。

  本文件用真实调用（带最小 HA 桩）钉死：
  ① `_read_manifest()` 是同步函数（由调用方送 executor），能读到版本号；
  ② `async_get_config_entry_diagnostics()` 里 manifest.json 的 open
     只发生在**非事件循环线程**；
  ③ 第二次调用命中缓存，完全不再 open。
"""

from __future__ import annotations

import asyncio
import builtins
import importlib.util
import inspect
import json
import pathlib
import sys
import threading
import types

INTEG = pathlib.Path(__file__).resolve().parent.parent / "custom_components" / "lixiang_auto"


def _stub_ha() -> None:
    if "homeassistant" in sys.modules and hasattr(sys.modules["homeassistant"], "_lixiang_stub"):
        return
    ha = types.ModuleType("homeassistant")
    ha.__path__ = []
    ha._lixiang_stub = True
    sys.modules["homeassistant"] = ha
    for name in ("config_entries", "core", "const", "exceptions", "helpers"):
        m = types.ModuleType("homeassistant." + name)
        m.__path__ = []
        sys.modules["homeassistant." + name] = m
    sys.modules["homeassistant.config_entries"].ConfigEntry = type("ConfigEntry", (), {})
    for attr in ("HomeAssistant", "ServiceCall", "callback"):
        setattr(sys.modules["homeassistant.core"], attr, object)


def _load() -> types.ModuleType:
    _stub_ha()
    if "lixiang_auto.diagnostics" in sys.modules:
        return sys.modules["lixiang_auto.diagnostics"]
    pkg = types.ModuleType("lixiang_auto")
    pkg.__path__ = [str(INTEG)]
    sys.modules.setdefault("lixiang_auto", pkg)
    for name in ("const",):
        full = f"lixiang_auto.{name}"
        if full in sys.modules:
            continue
        spec = importlib.util.spec_from_file_location(full, INTEG / f"{name}.py")
        mod = importlib.util.module_from_spec(spec)
        sys.modules[full] = mod
        spec.loader.exec_module(mod)
    spec = importlib.util.spec_from_file_location(
        "lixiang_auto.diagnostics", INTEG / "diagnostics.py")
    mod = importlib.util.module_from_spec(spec)
    sys.modules["lixiang_auto.diagnostics"] = mod
    spec.loader.exec_module(mod)
    return mod


diag = _load()


class _Entry:
    entry_id = "entry-1"
    unique_id = f"{diag.CONF_VIN and '13800138000'}"
    title = "理想汽车"
    version = 1
    state = "loaded"
    data = {"vin": "ABCDEFGHIJKLMNOPQ", "phone": "13800138000", "route_id": "r-1"}
    options: dict = {}


class _Hass:
    """只实现 diagnostics 用到的部分，并把 executor 作业真丢到线程里跑。"""

    def __init__(self) -> None:
        self.data: dict = {}
        self.calls: list[str] = []

    async def async_add_executor_job(self, func, *args):
        self.calls.append(func.__name__)
        loop = asyncio.get_running_loop()
        return await loop.run_in_executor(None, lambda: func(*args))


def test_read_manifest_is_sync_and_reads_version():
    assert not inspect.iscoroutinefunction(diag._read_manifest), (
        "_read_manifest 必须是同步函数，改 async 就不再需要 executor 了")
    diag._MANIFEST_CACHE.clear()
    got = diag._read_manifest()
    assert isinstance(got, dict)
    assert got.get("version"), "manifest 版本号没读到"


def test_manifest_open_happens_off_event_loop():
    """真正调用一次 diagnostics，检查 manifest.json 的 open 不在主线程。"""
    diag._MANIFEST_CACHE.clear()
    records: list[tuple[int, str]] = []
    real_open = builtins.open
    main_thread = threading.get_ident()

    def spy_open(file, *a, **kw):
        records.append((threading.get_ident(), str(file)))
        return real_open(file, *a, **kw)

    hass = _Hass()
    builtins.open = spy_open
    try:
        out = asyncio.run(diag.async_get_config_entry_diagnostics(hass, _Entry()))
    finally:
        builtins.open = real_open

    manifest_opens = [t for t, f in records if f.endswith("manifest.json")]
    assert manifest_opens, "没读到 manifest（测试前提失败）"
    assert all(t != main_thread for t in manifest_opens), (
        "manifest.json 仍在事件循环线程里被 open()：HA 会报 blocking call")
    assert "async_add_executor_job" in dir(hass)
    assert hass.calls == ["_read_manifest"], f"没走 executor: {hass.calls}"
    assert out["manifest"]["version"], "诊断输出缺版本号"


def test_manifest_read_cached_no_second_open():
    diag._MANIFEST_CACHE.clear()
    opens: list[str] = []
    real_open = builtins.open

    def spy_open(file, *a, **kw):
        opens.append(str(file))
        return real_open(file, *a, **kw)

    builtins.open = spy_open
    try:
        hass = _Hass()
        asyncio.run(diag.async_get_config_entry_diagnostics(hass, _Entry()))
        asyncio.run(diag.async_get_config_entry_diagnostics(hass, _Entry()))
    finally:
        builtins.open = real_open

    n = len([f for f in opens if f.endswith("manifest.json")])
    assert n == 1, f"manifest 被重复 open {n} 次（缓存失效）"
    json.loads(json.dumps(diag._MANIFEST_CACHE))  # 缓存内容可序列化
