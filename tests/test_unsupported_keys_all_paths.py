"""`data["unsupported_keys"]` 在所有轮询路径上都要带上（自检第 53 轮）。

## 背景

`sensor.py` 用 `data["unsupported_keys"]` 决定实体是否 `available`：

```python
if key in (data.get("unsupported_keys") or ()):
    return False
```

读不到这个键就当作「全支持」。而协调器原来**只在 `try` 成功路径**里写它
（`data["unsupported_keys"] = set(self._unsupported)`），两条「本轮没有新数据」
的路径都没写：

* 离线早退分支（车睡着时每轮都走，`_adapt_interval` 还会把间隔拉长 ⇒ 长时间
  反复走）；
* `except` 分支 —— 理想ONE/M01 的 `vss:get-batch` 恒返 503，**每轮**都走这里。

后果：某信号一旦被缺席计数判成「该车型不上报」（实体显示「不可用」），
下一次离线/失败轮询里这个判定就凭空消失，实体闪回 available（多半还带一个
上一帧的旧值），再下一轮又变 unavailable —— 记录器/logbook 里是持续的
可用性抖动，用户看到实体在列表里忽隐忽现。

「该车型不上报某信号」是车型常量属性，挂在 `self._unsupported` 上，本来就不
随本轮成败变化 ⇒ 收口到函数尾部一处写（成功 / 异常 / M 系共用），离线早退
分支单独写一次。
"""

from __future__ import annotations

import ast
import asyncio
from pathlib import Path

import pytest

from .test_vss_polled_stamp import _api, _drive_m01, _method, _mod

COORD = (Path(__file__).resolve().parent.parent
         / "custom_components" / "lixiang_auto" / "coordinator.py")


def _offline(mod, api, unsupported, *, prev=None):
    from .test_vss_polled_stamp import _coordinator
    coord = _coordinator(mod, api, online=False)
    coord._unsupported = set(unsupported)
    coord.data = prev
    return asyncio.run(coord._async_update_data())


# --------------------------------------------------------------- 行为用例
def test_offline_branch_carries_unsupported(monkeypatch):
    """离线早退分支：已判定「不支持」的键仍要透出（否则实体闪回可用）。"""
    li_api, mod = _mod(monkeypatch)
    data = _offline(mod, _api(li_api), {"stat_days"})
    assert data["unsupported_keys"] == {"stat_days"}


def test_m01_branch_carries_unsupported(monkeypatch):
    """M 系（理想ONE，VSS 恒 503 → except 分支）同样要透出。"""
    li_api, mod = _mod(monkeypatch)
    api = _api(li_api)
    api.set_last_vss = lambda vss: None
    coord_data = _drive_m01(mod, api, {"battery_level": {"value": 40}})
    assert "unsupported_keys" in coord_data
    assert coord_data["unsupported_keys"] == set()


def test_m01_branch_keeps_existing_verdict(monkeypatch):
    """M 系分支不得丢掉既有判定（先从 self._unsupported 取一份快照）。"""
    li_api, mod = _mod(monkeypatch)
    api = _api(li_api)
    from .test_vss_polled_stamp import _coordinator
    coord = _coordinator(mod, api, online=True)
    coord._unsupported = {"range_total_cltc"}
    coord._use_realtime_state = True
    coord.data = None
    coord._realtime_state_signals = lambda: {"battery_level": {"value": 40}}

    def _poll(paths):
        raise RuntimeError("HTTP 503")

    api.poll = _poll
    data = asyncio.run(coord._async_update_data())
    assert data["unsupported_keys"] == {"range_total_cltc"}


def test_success_branch_reflects_live_set(monkeypatch):
    """成功路径：信号重新出现 → `_unsupported` 被 discard，尾部要反映最新集合。"""
    li_api, mod = _mod(monkeypatch)
    api = _api(li_api)
    from .test_vss_polled_stamp import _coordinator
    coord = _coordinator(mod, api, online=True)
    keys = list(mod.VSS_PATHS)[:5]
    present = keys[0]
    coord._unsupported = {present, "stat_days"}
    api.poll = lambda paths: {
        "vss": {mod.VSS_PATHS[k]: {"value": 1} for k in keys},
        "polled_at": "2026-12-27 02:30:00",
    }
    data = asyncio.run(coord._async_update_data())
    assert present not in data["unsupported_keys"]
    assert "stat_days" in data["unsupported_keys"]


def test_all_paths_set_the_key(monkeypatch):
    """三条路径都必须写这个键（缺一条就回到「当作全支持」的老 bug）。"""
    li_api, mod = _mod(monkeypatch)
    api = _api(li_api)
    offline = _offline(mod, api, set())
    api2 = _api(li_api)
    m01 = _drive_m01(mod, api2, {"battery_level": {"value": 1}})
    api3 = _api(li_api)
    from .test_vss_polled_stamp import _coordinator
    coord = _coordinator(mod, api3, online=True)
    api3.poll = lambda paths: {"vss": {}, "polled_at": "x"}
    success = asyncio.run(coord._async_update_data())
    for name, data in (("offline", offline), ("m01", m01), ("success", success)):
        assert "unsupported_keys" in data, name
        assert isinstance(data["unsupported_keys"], set), name


def test_snapshot_is_a_copy(monkeypatch):
    """尾部写出的必须是副本：后续轮次改 `_unsupported` 不得污染上一帧 data。"""
    li_api, mod = _mod(monkeypatch)
    api = _api(li_api)
    data = _offline(mod, api, {"stat_days"})
    data["unsupported_keys"].add("battery_level")
    # 再跑一轮：上一帧被改过的副本不影响新帧
    li_api2, mod2 = _mod(monkeypatch)
    api2 = _api(li_api2)
    coord_prev = {"unsupported_keys": data["unsupported_keys"]}
    fresh = _offline(mod2, api2, {"stat_days"}, prev=coord_prev)
    assert fresh["unsupported_keys"] == {"stat_days"}


# ------------------------------------------------------------- 源码守卫
def _unsupported_writes(tree: ast.AST) -> list[tuple[ast.AST, bool]]:
    """返回 [(赋值节点, 是否在 Try 体内)]。"""
    out: list[tuple[ast.AST, bool]] = []

    def walk(node: ast.AST, in_try: bool):
        for child in ast.iter_child_nodes(node):
            next_in_try = in_try or isinstance(child, ast.Try)
            if isinstance(child, ast.Assign):
                for target in child.targets:
                    if (isinstance(target, ast.Subscript)
                            and "unsupported_keys" in ast.unparse(target)):
                        out.append((child, in_try))
            walk(child, next_in_try)

    walk(tree, False)
    return out


def test_has_write_outside_try(monkeypatch):
    """守卫：必须有写在 `try` 体外的写入点（except 分支才拿得到）。"""
    writes = _unsupported_writes(_method("_async_update_data"))
    assert writes, "找不到 unsupported_keys 的赋值"
    assert any(not in_try for _, in_try in writes), (
        "全部写入点都在 try 体内 → 异常/M 系分支又缺这个键")


def test_offline_block_sets_the_key(monkeypatch):
    """守卫：离线早退分支（`vss_skipped=车辆离线` 那一段）也要写。"""
    found = False
    for node in ast.walk(_method("_async_update_data")):
        for field in ("body", "orelse", "finalbody"):
            stmts = getattr(node, field, None)
            if not isinstance(stmts, list):
                continue
            has_skip = any(
                isinstance(s, ast.Assign)
                and "vss_skipped" in ast.unparse(s)
                and "车辆离线" in ast.unparse(s.value)
                for s in stmts)
            has_keys = any(
                isinstance(s, ast.Assign)
                and "unsupported_keys" in ast.unparse(s)
                for s in stmts)
            if has_skip and has_keys:
                found = True
    assert found, "离线分支没写 unsupported_keys"


def test_write_sites_are_two(monkeypatch):
    """守卫：两处（尾部一处 + 离线早退一处），多一处就是又散开了。"""
    assert len(_unsupported_writes(_method("_async_update_data"))) == 2


def test_no_write_inside_absent_block_only(monkeypatch):
    """守卫：不得再写回 `try` 内部（尾部一处已覆盖成功路径）。"""
    writes = _unsupported_writes(_method("_async_update_data"))
    assert [in_try for _, in_try in writes] == [False, False]
