"""本月数据（里程 / 充电量）的刷新时间戳 —— **只有真拿到新数据才算「拉过了」**（自检第 64 轮）。

## 背景

`_async_update_data` 开头的月度块里，两个接口（`get_travel_current_month_km`、
`get_charge_current_month_kwh`）1 小时拉一次，注释承诺「失败 5 分钟重试」。
但旧代码把「是否成功」判成 **缓存非空**：

    _mc = self._month_cache.get(_rid3) or {}      # ← 这是【上一轮】的缓存
    ...
    if _mc:
        self._month_cache[_rid3] = _mc
        self._month_ts[_rid3] = _now3             # 写成「刚拉过」
    else:
        self._month_ts[_rid3] = _now3 - 3600 + 300

于是「上一轮成功过、本轮两个接口全失败」这条最常见的失败路径，
`_mc` 依旧非空 → 时间戳照样推成 `now` → 失败**不再** 5 分钟重试，
整段本月数据要空转到下一个整周期（1 小时）。与第 43 轮
「分频缓存把空响应算拉过了」是同一族问题。

修法：抽 `_month_stamp(now, had_new)` —— 判据换成「本轮至少一个接口返回了
非 None」（`_had_new3`）；没拿到就倒推成 `retry` 秒后重试。缓存值本身不动，
旧值继续可供实体展示（`month_*` 不会变 unknown）。
"""

from __future__ import annotations

import ast
import asyncio
import time
from pathlib import Path

import pytest

from .test_vss_polled_stamp import _api, _coordinator, _mod

_INTEG = Path(__file__).resolve().parent.parent / "custom_components" / "lixiang_auto"
COORD = _INTEG / "coordinator.py"

SRC = COORD.read_text(encoding="utf-8")


def _helper_src() -> str:
    start = SRC.find("MONTH_REFRESH_SECONDS = 3600")
    if start < 0:          # 回退 coordinator.py 反证时这组助手还不存在
        return ""
    return SRC[start:SRC.index("def _jitter(")]


NS: dict = {}
exec(_helper_src(), NS)  # noqa: S102

STAMP = NS.get("_month_stamp")
INTERVAL = NS.get("MONTH_REFRESH_SECONDS", 3600)
RETRY = NS.get("MONTH_RETRY_SECONDS", 300)

# ★ 回落桩：回退 coordinator.py 反证时助手不存在，直接 NS[...] 会在收集阶段
#   KeyError 导致整模块 error（无法计数）。桩按旧口径「永远写成 now」。
if STAMP is None:  # pragma: no cover - 只在反证时生效
    def STAMP(now, had_new, *, interval=INTERVAL, retry=RETRY):
        return now


class TestMonthStampHelper:
    def test_constants(self):
        assert INTERVAL == 3600
        assert RETRY == 300

    @pytest.mark.parametrize("now", [0.0, 1.0, 1000.0, 1735678800.0])
    def test_had_new_returns_now(self, now):
        assert STAMP(now, True) == now

    @pytest.mark.parametrize("now", [0.0, 1000.0, 1735678800.0])
    def test_no_new_data_retries_in_retry_seconds(self, now):
        got = STAMP(now, False)
        assert got == now - INTERVAL + RETRY
        # 关键是「距下一次刷新的剩余时间」= retry，不是整整一个周期
        assert (now - got) == INTERVAL - RETRY

    def test_explicit_interval_retry(self):
        assert STAMP(500.0, False, interval=3600, retry=300) == 500.0 - 3300
        assert STAMP(500.0, True, interval=3600, retry=300) == 500.0


def _unparse(node) -> str:
    """剥掉 docstring 再 unparse（避免文档串里的旧字面影响断言）。"""
    node = ast.parse(ast.unparse(node)).body[0]
    body = node.body
    if body and isinstance(body[0], ast.Expr) and isinstance(
            body[0].value, ast.Constant) and isinstance(body[0].value.value, str):
        node.body = body[1:] or [ast.Pass()]
    return ast.unparse(node)


def _update_data_node() -> ast.AST:
    tree = ast.parse(SRC)
    for node in ast.walk(tree):
        if (isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))
                and node.name == "_async_update_data"):
            return node
    pytest.fail("未找到 _async_update_data")


class TestUpdateDataUsesHadNew:


    def test_calls_month_stamp_with_had_new(self):
        src = _unparse(_update_data_node())
        assert src.count("_month_stamp(") == 1, "时间戳必须只经 _month_stamp 写"
        assert "_month_stamp(_now3, _had_new3)" in src

    def test_had_new_set_at_both_success_branches(self):
        src = _unparse(_update_data_node())
        assert src.count("_had_new3 = True") == 2, (
            "两个接口各自拿到非 None 时都要标记 _had_new3")
        assert src.count("_had_new3 = False") == 1

    def test_old_cache_nonempty_judgement_gone(self):
        src = _unparse(_update_data_node())
        # 旧写法：用缓存非空判成功、把时间戳写成 now
        assert "self._month_ts[_rid3] = _now3" not in src
        assert "_now3 - 3600 + 300" not in src


class TestUpdateDataBehaviour:
    """真驱动一轮 `_async_update_data`：M 系空帧 + 月度接口全 None。"""

    def _drive(self, monkeypatch, *, km=None, chg=None, cached=None, ts=0.0):
        li_api, mod = _mod(monkeypatch)
        api = _api(li_api)
        api.get_travel_current_month_km = lambda: km
        api.get_charge_current_month_kwh = lambda: chg

        def _poll(paths):
            raise RuntimeError("HTTP 503: vss:get-batch not available")

        api.poll = _poll
        coord = _coordinator(mod, api, online=True)
        coord._use_realtime_state = True
        coord.data = None
        coord._realtime_state_signals = dict
        rid = coord._rid()
        if cached is not None:
            coord._month_cache[rid] = dict(cached)
        if ts:
            coord._month_ts[rid] = ts
        asyncio.run(coord._async_update_data())
        return coord, rid

    def test_all_failed_with_stale_cache_retries_in_5_minutes(self, monkeypatch):
        before = time.time()
        coord, rid = self._drive(monkeypatch, cached={"month_km": 800})
        after = time.time()
        stamp = coord._month_ts[rid]
        # 时间戳必须落在 [before - 3300, after - 3300] 这一小段里
        assert before - 3300 <= stamp <= after - 3300, (
            f"本轮两个接口全失败，时间戳应倒推 3300 秒（5 分钟后重试），实际 {stamp}")
        # 旧缓存不能丢（实体仍能显示旧值）
        assert coord._month_cache[rid].get("month_km") == 800

    def test_all_failed_without_cache_retries_in_5_minutes(self, monkeypatch):
        before = time.time()
        coord, rid = self._drive(monkeypatch)
        after = time.time()
        stamp = coord._month_ts[rid]
        assert before - 3300 <= stamp <= after - 3300
        assert coord._month_cache.get(rid) in (None, {})

    def test_one_branch_new_data_stamps_now(self, monkeypatch):
        before = time.time()
        coord, rid = self._drive(monkeypatch, km={"km": 900, "days": 12})
        after = time.time()
        stamp = coord._month_ts[rid]
        assert before <= stamp <= after, "拿到新数据就该推到现在"
        assert coord._month_cache[rid]["month_km"] == 900

    def test_partial_success_still_refreshes_whole_cache(self, monkeypatch):
        """只有一个接口有数据 → 时间戳推到现在，另一支的旧值保留。"""
        before = time.time()
        coord, rid = self._drive(
            monkeypatch, chg={"total_kwh": 120, "total_times": 9},
            cached={"month_km": 800})
        after = time.time()
        assert before <= coord._month_ts[rid] <= after
        mcd = coord._month_cache[rid]
        assert mcd["month_km"] == 800
        assert mcd["month_charge_kwh"] == 120
        assert mcd["month_charge_times"] == 9
