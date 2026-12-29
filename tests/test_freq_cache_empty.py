"""分频轮询（中频/低频）缓存落盘 —— **空响应不算「拉过了」**（自检第 43 轮）。

## 背景

`_async_update_data` 里三档分频：高频每轮拉、中频 `MID_FREQ_INTERVAL`(1h)、
低频 `LOW_FREQ_INTERVAL`(24h)。旧写法是：

    self._mid_freq_cache[rid] = mid_vss.get("vss") or {}
    self._mid_freq_ts[rid] = now

问题：**空响应也被当成成功**。`or {}` 把缓存覆盖成空字典，时间戳又推到
`now`，于是一 次空返回（服务端偶发返回 `{"vss": {}}`、单条路径全没命中、
或某次请求只回了一半）的后果是：

  · 中频实体（充电/胎压/座椅）整整 **1 小时**没有值 → 卡片上 unknown；
  · 低频实体（OTA/保养/配置）整整 **24 小时**没有值；
  · `data["vss"]` 里没有这些 key ⇒ 缺席计数每轮 +1，累计到
    `ABSENT_MINUTES_TO_UNSUPPORTED`(150min) 的阈值后还会把它们写进
    「判定该车型不支持（实体将显示为不可用）」的 info 日志，实体永久不可用。

修法：抽 `_store_freq_result` —— 空响应**不动缓存**，时间戳倒推成
`now - interval + FREQ_RETRY_SECONDS`，即 5 分钟后重试，而不是等整周期。
"""

from __future__ import annotations

from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
COORD = ROOT / "custom_components" / "lixiang_auto" / "coordinator.py"


def _helpers_src() -> str:
    src = COORD.read_text(encoding="utf-8")
    start = src.find("FREQ_RETRY_SECONDS = 300")
    if start < 0:            # 回退 coordinator.py 反证时这一组助手还不存在
        return ""
    return src[start:src.index("def _jitter(")]


NS: dict = {}
exec(_helpers_src(), NS)  # noqa: S102

STORE = NS.get("_store_freq_result")
VSS_DICT = NS.get("_vss_dict")
RETRY = NS.get("FREQ_RETRY_SECONDS", 0)

# ★ 回落桩：回退 coordinator.py 反证时助手不存在，直接 NS[...] 会在**收集阶段**
#   KeyError 导致整模块 error（无法计数）。这里给「旧实现等价物」让用例逐个 fail。
if STORE is None:  # pragma: no cover - 只在反证时生效
    def STORE(cache, stamps, rid, payload, *, now, interval):  # noqa: N802
        cache[rid] = (payload or {}).get("vss") or {}
        stamps[rid] = now
        return cache[rid]

if VSS_DICT is None:  # pragma: no cover - 只在反证时生效
    def VSS_DICT(payload):  # noqa: N802
        return payload["vss"]


MID = 3600
LOW = 86400


class TestVssDict:
    @pytest.mark.parametrize("payload, expected", [
        ({"vss": {"a": {"value": 1}}}, {"a": {"value": 1}}),
        ({"vss": {}}, {}),
        ({"vss": None}, {}),
        ({"vss": []}, {}),
        ({}, {}),
        (None, {}),
        ("boom", {}),
        ([], {}),
    ])
    def test_forms(self, payload, expected):
        assert VSS_DICT(payload) == expected


class TestStoreFreqResult:
    def test_fresh_data_commits(self):
        cache, stamps = {}, {}
        out = STORE(cache, stamps, "rid1", {"vss": {"a": {"value": 1}}},
                    now=1000.0, interval=MID)
        assert out == {"a": {"value": 1}}
        assert cache["rid1"] == {"a": {"value": 1}}
        assert stamps["rid1"] == 1000.0

    @pytest.mark.parametrize("payload", [
        {"vss": {}}, {}, None, "boom", {"vss": None},
    ])
    def test_empty_keeps_previous_cache(self, payload):
        """★ 核心：空响应不许把已缓存的中频/低频信号擦成空。"""
        old = {"tire_fl": {"value": 2.4}}
        cache, stamps = {"rid1": old}, {"rid1": 100.0}
        out = STORE(cache, stamps, "rid1", payload, now=5000.0, interval=MID)
        assert out == {}
        assert cache["rid1"] == old, "空响应覆盖了旧缓存 → 实体空一小时/一天"

    @pytest.mark.parametrize("payload", [{"vss": {}}, {}, None])
    def test_empty_schedules_retry_not_full_interval(self, payload):
        """空响应后 5 分钟重试，而不是等 1h / 24h。"""
        cache, stamps = {}, {}
        now = 10_000.0
        STORE(cache, stamps, "rid1", payload, now=now, interval=LOW)
        assert stamps["rid1"] == now - LOW + RETRY

        def need(now2, interval):
            return now2 - stamps["rid1"] > interval

        assert need(now, LOW) is False, "空响应后立刻又拉（浪费请求）"
        assert need(now + 10, LOW) is False
        assert need(now + RETRY + 1, LOW) is True, "5 分钟后必须重试"

    def test_first_pull_empty_then_recovery(self):
        """首次拉取就空 → 之后一旦拿到数据就正常落盘。"""
        cache, stamps = {}, {}
        t = 100.0
        STORE(cache, stamps, "rid1", {"vss": {}}, now=t, interval=MID)
        assert "rid1" not in cache
        t += RETRY + 1
        out = STORE(cache, stamps, "rid1", {"vss": {"b": {"value": 1}}},
                    now=t, interval=MID)
        assert out == {"b": {"value": 1}}
        assert cache["rid1"] == {"b": {"value": 1}}
        assert stamps["rid1"] == t

    def test_per_vehicle_isolation(self):
        """一个 rid 空响应不影响另一个 rid 的缓存/时间戳。"""
        cache = {"rid1": {"a": {"value": 1}}, "rid2": {"b": {"value": 2}}}
        stamps = {"rid1": 10.0, "rid2": 20.0}
        STORE(cache, stamps, "rid1", {"vss": {}}, now=999.0, interval=MID)
        assert cache["rid1"] == {"a": {"value": 1}}
        assert cache["rid2"] == {"b": {"value": 2}}
        assert stamps["rid2"] == 20.0

    def test_merge_semantics_unchanged(self):
        """有数据时整份替换（服务端下发的就是全量，不做增量合并）。"""
        cache = {"rid1": {"old": {"value": 9}, "a": {"value": 1}}}
        stamps: dict = {}
        STORE(cache, stamps, "rid1", {"vss": {"a": {"value": 2}}},
              now=1.0, interval=MID)
        assert cache["rid1"] == {"a": {"value": 2}}


class TestSourceGuards:
    @staticmethod
    def _update_body() -> str:
        """`_async_update_data` 是整个文件最后一个函数（切到 EOF）。"""
        src = COORD.read_text(encoding="utf-8")
        return src[src.index("async def _async_update_data"):]

    @staticmethod
    def _code_lines() -> list[str]:
        """只看代码（`#` 之后是注释，注释里会引用旧写法）。"""
        body = TestSourceGuards._update_body()
        return [ln.split("#", 1)[0] for ln in body.splitlines()]

    def test_cache_writes_go_through_helper(self):
        """不许再直接给分频缓存/时间戳赋值（那正是「空响应也落盘」的来源）。"""
        for line in self._code_lines():
            assert "_freq_cache[" not in line, f"缓存赋值应走 _store_freq_result: {line.strip()}"
            assert "_freq_ts[" not in line, f"时间戳赋值应走 _store_freq_result: {line.strip()}"

    def test_no_empty_or_fallback_commit(self):
        """分频相关代码里不许出现 `... or {}` 兜底后照样提交。"""
        for line in self._code_lines():
            if "_freq_cache" in line or "_freq_ts" in line:
                assert "or {}" not in line, line.strip()

    def test_both_branches_use_helper(self):
        body = self._update_body()
        assert body.count("_store_freq_result(") == 2, "中频/低频两处都要走助手"
        assert body.count("FREQ_RETRY_SECONDS") >= 2, "空响应要按重试间隔安排下一次"

    def test_helper_documented(self):
        src = COORD.read_text(encoding="utf-8")
        assert "def _store_freq_result(cache: dict, stamps: dict, rid: str," in src
        assert "def _vss_dict(payload: object) -> dict:" in src
