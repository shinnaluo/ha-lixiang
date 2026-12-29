"""轮询时间戳（`data["vss_polled_at"]`）写侧口径统一（自检第 51 轮）。

## 背景

`_async_update_data` 有三处写 `data["vss_polled_at"]`：

| 路径 | 旧写法 | 形态 |
|------|--------|------|
| 正常 VSS 成功 | `vss.get("polled_at")` | `"2026-12-27 01:12:34"`（`li_api.poll()` 用 `strftime("%F %T")`）|
| 车辆离线（保留上一帧）| `(self.data or {}).get("vss_polled_at")` | 上一帧同形 |
| **M 系（理想ONE/M01）** | **`now`** | **`time.monotonic()` 浮点秒 = 进程运行时长** |

第三条是本轮的 bug：ONE 的 `vss:get-batch` 恒返 503，实时信号只能从
`except` 里的 `real-time-state` 分支进 → 那条分支写的是
`data["vss_polled_at"] = now`，而 `now` 是 `time.monotonic()`。

消费方直读这个值：

* `sensor.py:954` → `attrs["轮询时间"] = polled` ⇒ ONE 上**每个**传感器的
  「轮询时间」属性都显示成 `8123.456789` 这种数字（既不是时间也没法读）；
* `diagnostics.py:123` → 导出文件里同字段也是浮点秒。

修法：抽模块级 `_polled_stamp()`（本地时间 `%F %T`，与 `li_api.poll()` 同形），
M 系分支改调它；并且**本次没取到数据**（映射为空）时不推进时间戳，
沿用上一帧 —— 免得「轮询时间」比实际数据还新。
"""

from __future__ import annotations

import ast
import asyncio
import importlib.util
import re
import sys
import time
import types
from pathlib import Path
from unittest.mock import AsyncMock

import pytest

from .test_hmi_platform_mesh import _install_ha_stubs, _load_li_api

_INTEG = Path(__file__).resolve().parent.parent / "custom_components" / "lixiang_auto"
COORD = _INTEG / "coordinator.py"

_STAMP_RE = re.compile(r"^\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2}$")


# ---------------------------------------------------------------- 加载
def _mod(monkeypatch):
    """加载 coordinator 模块（DataUpdateCoordinator 用最小桩替身）。"""
    li_api = _load_li_api()
    ha_uc = sys.modules["homeassistant.helpers.update_coordinator"]

    class _Coord:
        def __class_getitem__(cls, item):   # noqa: N805
            return cls

        def __init__(self, hass=None, *args, **kwargs):
            self.hass = hass
            self.data = None

    monkeypatch.setattr(ha_uc, "DataUpdateCoordinator", _Coord, raising=False)
    monkeypatch.setattr(ha_uc, "UpdateFailed", Exception, raising=False)
    monkeypatch.setattr(
        sys.modules["homeassistant.exceptions"], "ConfigEntryAuthFailed",
        type("AuthFailed", (Exception,), {}), raising=False)
    spec = importlib.util.spec_from_file_location(
        "lixiang_auto.coordinator", COORD)
    mod = importlib.util.module_from_spec(spec)
    sys.modules["lixiang_auto.coordinator"] = mod
    spec.loader.exec_module(mod)
    return li_api, mod


def _api(li_api):
    api = object.__new__(li_api.LiApiClient)
    api._vin = "TESTVIN"
    api._last_vss = {}
    api.set_last_vss = lambda vss: api._last_vss.update(vss or {})
    api._hmi_platform = lambda: "1"        # M 系
    return api


def _coordinator(mod, api, *, online=True):
    async def _exec(fn, *args):
        return fn(*args)

    coord = mod.LiCarCoordinator(
        types.SimpleNamespace(async_add_executor_job=_exec),
        types.SimpleNamespace(update=AsyncMock(return_value={})),
        api,
    )
    coord._owner_only_skip = AsyncMock(return_value=True)
    coord._async_online = AsyncMock(return_value=online)
    return coord


def _drive_m01(mod, api, mapped, *, prev=None):
    """跑一轮 M 系：VSS 抛 503，只能走 real-time-state 分支。"""
    coord = _coordinator(mod, api, online=True)
    coord._use_realtime_state = True
    coord.data = prev
    coord._realtime_state_signals = lambda: mapped

    def _poll(paths):
        raise RuntimeError("HTTP 503: vss:get-batch not available")

    api.poll = _poll
    return asyncio.run(coord._async_update_data())


# ------------------------------------------------------- 助手：格式与来源
def test_helper_returns_local_time_string(monkeypatch):
    """`_polled_stamp()` 必须是 `%F %T` 本地时间串，不是浮点秒。"""
    _li_api, mod = _mod(monkeypatch)
    stamp = mod._polled_stamp()
    assert isinstance(stamp, str)
    assert _STAMP_RE.match(stamp), stamp
    parsed = time.strptime(stamp, "%Y-%m-%d %H:%M:%S")
    assert abs(time.mktime(parsed) - time.time()) < 5


def test_helper_matches_li_api_poll_format(monkeypatch):
    """M 系分支与 `li_api.poll()` 必须写同一个格式（否则前端两种形态）。"""
    _li_api, mod = _mod(monkeypatch)
    poll_src = (_INTEG / "li_api.py").read_text(encoding="utf-8")
    assert 'strftime("%F %T")' in poll_src
    helper_src = ast.unparse(_method("_polled_stamp"))
    assert '"%F %T"' in helper_src.replace("'", '"') or "%F %T" in helper_src


def test_helper_is_module_level(monkeypatch):
    """助手必须模块级（两条数据路径共用同一实现）。"""
    tree = ast.parse(COORD.read_text(encoding="utf-8"))
    assert "_polled_stamp" in [n.name for n in tree.body
                               if isinstance(n, ast.FunctionDef)]


# -------------------------------------------------------------- 行为用例
def test_m01_branch_writes_string_stamp(monkeypatch):
    """M 系分支：拿到数据时写的是「时间串」，不再是把 monotonic 浮点塞进去。"""
    li_api, mod = _mod(monkeypatch)
    api = _api(li_api)
    data = _drive_m01(mod, api, {"battery_level": {"value": 62, "ts": "x"}})
    stamp = data["vss_polled_at"]
    assert isinstance(stamp, str), f"M 系分支写入了浮点秒: {stamp!r}"
    assert _STAMP_RE.match(stamp), stamp


def test_m01_branch_keeps_prev_when_empty(monkeypatch):
    """M 系本次没取到数据（映射为空）→ 不推进时间戳，沿用上一帧。"""
    li_api, mod = _mod(monkeypatch)
    api = _api(li_api)
    prev_stamp = "2026-12-26 23:00:00"
    data = _drive_m01(mod, api, {}, prev={"vss_polled_at": prev_stamp,
                                          "vss": {"battery_level": {"value": 1}}})
    assert data["vss_polled_at"] == prev_stamp
    # 自检第 52 轮：既然时间戳沿用上一帧，数据也要一起沿用（否则时间戳说旧、
    # 数据说空，两边自相矛盾）；具体口径见 test_m01_empty_frame.py
    assert data["vss"].get("battery_level", {}).get("value") == 1


def test_m01_branch_none_when_no_prev(monkeypatch):
    """首次失败且没有上一帧 → None（属性不出现），不能是浮点秒。"""
    li_api, mod = _mod(monkeypatch)
    api = _api(li_api)
    data = _drive_m01(mod, api, None)
    assert data["vss_polled_at"] is None


def test_offline_branch_keeps_prev(monkeypatch):
    """回归：离线分支保留上一帧时间戳（第 51 轮不得改坏）。"""
    li_api, mod = _mod(monkeypatch)
    api = _api(li_api)
    coord = _coordinator(mod, api, online=False)
    prev_stamp = "2026-12-26 22:00:00"
    coord.data = {"vss_polled_at": prev_stamp,
                  "vss": {"battery_level": {"value": 50}}}
    api.poll = lambda paths: {"vss": {}}
    data = asyncio.run(coord._async_update_data())
    assert data["vss_polled_at"] == prev_stamp
    assert data["vss"] == {"battery_level": {"value": 50}}


def test_success_branch_keeps_api_stamp(monkeypatch):
    """回归：正常路径沿用 `li_api.poll()` 给的时间串。"""
    li_api, mod = _mod(monkeypatch)
    api = _api(li_api)
    coord = _coordinator(mod, api, online=True)
    api.poll = lambda paths: {"vss": {mod.VSS_PATHS["battery_level"]: {"value": 88}},
                              "polled_at": "2026-12-27 01:00:00"}
    data = asyncio.run(coord._async_update_data())
    assert data["vss_polled_at"] == "2026-12-27 01:00:00"
    assert data["vss"].get("battery_level", {}).get("value") == 88


# ------------------------------------------------------------- 源码守卫
def _method(name: str) -> ast.AST:
    tree = ast.parse(COORD.read_text(encoding="utf-8"))
    for node in ast.walk(tree):
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) and node.name == name:
            return node
    raise AssertionError(f"找不到方法 {name}")


def _polled_assigns(monkeypatch) -> list[ast.AST]:
    out = []
    for node in ast.walk(_method("_async_update_data")):
        if not isinstance(node, ast.Assign):
            continue
        for target in node.targets:
            if isinstance(target, ast.Subscript):
                src = ast.unparse(target)
                if "vss_polled_at" in src:
                    out.append(node.value)
    return out


def test_no_monotonic_into_polled_at(monkeypatch):
    """任何一处都不得把 `now`（monotonic）写进 `vss_polled_at`。"""
    values = _polled_assigns(monkeypatch)
    assert values, "找不到 vss_polled_at 的赋值"
    for value in values:
        names = {n.id for n in ast.walk(value) if isinstance(n, ast.Name)}
        assert "now" not in names, ast.unparse(value)


def test_polled_at_has_four_write_sites(monkeypatch):
    """四条路径（成功 / 离线 / M 系 / VSS 失败沿用上一帧）都要写，少一条就是回归。"""
    assert len(_polled_assigns(monkeypatch)) == 4


def test_m01_branch_calls_polled_stamp(monkeypatch):
    """M 系写入点必须经由 `_polled_stamp()`。"""
    body = ast.unparse(_method("_async_update_data"))
    assert "_polled_stamp()" in body
