"""空调开关「回读确认」的读法与 ts 形态 —— 自检第 61 轮.

★ 缺陷（本测试锁定）：`LiCarClimate` 的空调回执确认路径与读侧（`_ac_running`）
  是**两份独立实现**，而且时间戳比较拿的是原始串：

  ① `_ac_switch_sample()` 自带白名单 `value in ("1", "1.0", "ON", "TRUE")` ——
     与 `_ac_on_state`（第 55 轮收口的那份）同一语义、形态覆盖已分叉：
     `"1.00"` / `"01"` 一类文本浮点在读侧判「运行」，在这里却读不出 → 回读确认
     拿不到 before 状态 → 明明执行了也报「空调控制失败」（第 19/55 轮同类）。
     此外 `... .get(KEY_AC_ON) or {}` 只挡 None/空，键值是字符串时 `.get` 直接
     AttributeError（在 `try` 之外，连 `label_command_error` 都包不住）。

  ② `_confirm_ac_switch()` 的「新 ts 比发前更新」是**字符串比较** `timestamp > before_ts`：

     · M 系（real-time-state）ts 是 `str(timestamp)`，epoch 数字串，秒 / 毫秒都可能 ——
       位数一变字典序就不等于时间序：同一时刻 `"1735678800000" > "1735678800"`
       恒真 ⇒ 同一帧也能算「更新了」→ 假确认成功；
     · X 系 ts 是本地时间文本，字典序恰好对但没有校验；
     · before_ts = `"0"`（服务端从未上报）是真值字符串，`not before_ts` 拦不住 →
       不可信基线也能确认成功。

  修法：`_ac_switch_sample` 改调 `_ac_on_state`（唯一实现）、非 dict 信号按「无信号」；
  `_confirm_ac_switch` 两端都过 `flag_values.signal_seconds()`（epoch 秒/毫秒、
  本地时间文本 `%F %T`、ISO "T" 分隔统一归一），任一端认不出一律不确认。
"""
from __future__ import annotations

import ast
import asyncio
import logging
import re
import types
from pathlib import Path

import pytest
from flag_values import signal_seconds

from .test_climate_optimistic_ttl import (
    _class,
    _compile,
    _load,
    _method,
    _module_func,
    _ns,
)

INTEG = Path(__file__).resolve().parent.parent / "custom_components" / "lixiang_auto"
SRC = (INTEG / "climate.py").read_text(encoding="utf-8")
TREE = ast.parse(SRC)
_CLS = _class("LiCarClimate")

# ---------- 从真实源码里抽函数（不 import HA） ----------

NS = _ns()
NS["Any"] = object          # 抽出的（模块级）函数带 `val: Any` 注解，需要可解析
NS["_LOGGER"] = logging.getLogger("lixiang_auto.test_confirm_sample")
NS["signal_seconds"] = signal_seconds
_load(_compile(_module_func("_ac_on_state")), NS)
_load(_compile(_method(_CLS, "_ac_switch_sample")), NS)
_load(_compile(_method(_CLS, "_confirm_ac_switch")), NS)

_sample = NS["_ac_switch_sample"]
_confirm = NS["_confirm_ac_switch"]
_ac_on_state = NS["_ac_on_state"]


def _run(coro):
    return asyncio.run(coro)


class _Ent:
    """最小 self 桩：只提供回读确认真正用到的东西。"""

    _ac_switch_sample = _sample
    _confirm_ac_switch = _confirm

    def __init__(self, vss, after=None, *, ok=True):
        self.coordinator = types.SimpleNamespace(
            data={"vss": vss},
            last_update_success=ok,
            async_request_refresh=self._refresh,
        )
        self._after = after

    async def _refresh(self):
        if self._after is not None:
            self.coordinator.data = {"vss": self._after}


def _vss(value, ts):
    return {"ac_on": {"value": value, "ts": ts}}


# ---------- ① signal_seconds 形态矩阵 ----------

@pytest.mark.parametrize(("raw", "expect"), [
    (1735678901, 1735678901.0),
    (1735678901.5, 1735678901.5),
    ("1735678901", 1735678901.0),
    (" 1735678901 ", 1735678901.0),
    ("1735678901.0", 1735678901.0),
    # 毫秒形态（≥ 1e11）→ 归一到秒，才能与秒级形态同尺度比较
    ("1735678800000", 1735678800.0),
    (1735678800000, 1735678800.0),
    # 本地时间文本（VSS tsFormat）与 ISO "T" 分隔
    ("2026-09-23 20:15:32", signal_seconds("2026-09-23 20:15:32")),
    ("2026-12-23T10:00:10", signal_seconds("2026-12-23 10:00:10")),
    ("2026-09-23 20:15:32.123", signal_seconds("2026-09-23 20:15:32")),
    # 占位 / 不可信 → None
    (None, None),
    (True, None),
    (False, None),
    ("0", None),
    (0, None),
    (0.0, None),
    ("", None),
    ("   ", None),
    ("N/A", None),
    ("--", None),
    ("unknown", None),
    (float("nan"), None),
    (float("inf"), None),
    (-1735678901, None),
])
def test_signal_seconds_matrix(raw, expect):
    assert signal_seconds(raw) == expect


def test_signal_seconds_text_and_iso_agree():
    """同一时刻的文本 / "T" 分隔 / epoch 三种写法归一后必须相等。"""
    text = "2026-12-23 10:00:10"
    iso = "2026-12-23T10:00:10"
    epoch = signal_seconds(text)
    assert epoch is not None
    assert signal_seconds(iso) == epoch
    assert signal_seconds(str(int(epoch))) == float(int(epoch))


def test_signal_seconds_same_instant_across_units():
    """同一时刻的秒级 / 毫秒级写法归一后相等（这是第 61 轮要修的假确认根因）。"""
    assert signal_seconds("1735678800") == signal_seconds("1735678800000")
    assert signal_seconds("1735678810") > signal_seconds("1735678800000")
    assert signal_seconds("1735678700") < signal_seconds("1735678800000")


# ---------- ② `_ac_switch_sample` 与 `_ac_on_state` 同口径 ----------

@pytest.mark.parametrize(("raw", "expect"), [
    ("1", True),
    ("1.0", True),
    ("1.00", True),        # 旧白名单读不出 → 回读确认恒失败
    ("1.000", True),
    ("01", True),
    (" 1 ", True),
    (1, True),
    (1.0, True),
    ("ON", True),
    ("true", True),
    (True, True),
    ("0", False),
    ("0.0", False),
    ("0.00", False),
    (" 0 ", False),
    (0, False),
    (0.0, False),
    ("OFF", False),
    ("false", False),
    (False, False),
    (None, None),
    ("", None),
    ("N/A", None),
    ("2", None),
    ("unknown", None),
])
def test_sample_matches_read_side(raw, expect):
    ent = _Ent(_vss(raw, "2026-12-23 10:00:00"))
    state, ts = ent._ac_switch_sample()
    assert state is expect or state == expect
    assert ts == "2026-12-23 10:00:00"
    # 与读侧唯一实现完全一致（这就是「单源」的断言）
    assert _ac_on_state(raw) == state


@pytest.mark.parametrize("signal", [None, "1", ["1"], 0, False])
def test_sample_handles_non_dict_signal(signal):
    """键值不是 dict（或整块缺失）→ (None, "")，不抛 AttributeError。"""
    vss = {} if signal is None else {"ac_on": signal}
    ent = _Ent(vss)
    assert ent._ac_switch_sample() == (None, "")


def test_sample_dict_without_ts_keeps_none():
    """dict 但没 ts（信号在、没有时间戳）→ 状态照读，ts 保持原样（None）。"""
    ent = _Ent({"ac_on": {}})
    assert ent._ac_switch_sample() == (None, None)


def test_sample_missing_key():
    assert _Ent({})._ac_switch_sample() == (None, "")


# ---------- ③ `_confirm_ac_switch` 的时间戳语义 ----------

@pytest.mark.parametrize(("before_ts", "after_ts", "expect"), [
    # 文本形态（X 系）：新时间 → 确认
    ("2026-12-23 10:00:00", "2026-12-23 10:00:10", True),
    ("2026-12-23T10:00:00", "2026-12-23T10:00:10", True),
    # 文本形态：同一秒 / 更旧 → 不确认
    ("2026-12-23 10:00:10", "2026-12-23 10:00:10", False),
    ("2026-12-23 10:00:10", "2026-12-23 10:00:00", False),
    # epoch 秒（M 系）
    ("1735678800", "1735678810", True),
    ("1735678800", "1735678800", False),
    ("1735678810", "1735678800", False),
    # ★ 秒 vs 毫秒同一时刻：旧串比较 `"…000" > "…800"` 恒真 → 假确认
    ("1735678800", "1735678800000", False),
    ("1735678800000", "1735678800", False),
    # ★ 秒 vs 毫秒，确实更晚（毫秒值字面更长，但时间上更晚）
    ("1735678800000", "1735678805000", True),
    # ★ before_ts = "0"（服务端从未上报）是真值字符串，旧实现会放行
    ("0", "1735678810", False),
    ("0", "2026-12-23 10:00:10", False),
    # after_ts 占位 / 认不出 → 无法证明更新
    ("1735678800", "0", False),
    ("1735678800", "", False),
    ("1735678800", None, False),
    ("1735678800", "N/A", False),
    # before 认不出 → 不确认
    ("N/A", "1735678810", False),
    ("", "1735678810", False),
])
def test_confirm_timestamp_forms(before_ts, after_ts, expect):
    ent = _Ent(_vss("0", before_ts), _vss("1", after_ts))
    assert _run(ent._confirm_ac_switch((False, before_ts), True)) is expect


def test_confirm_requires_opposite_before_state():
    """发前状态已是目标（或未知）→ 不确认（防把原有状态当命令生效）。"""
    ent = _Ent(_vss("0", "2026-12-23 10:00:00"), _vss("1", "2026-12-23 10:00:10"))
    assert _run(ent._confirm_ac_switch((True, "2026-12-23 10:00:00"), True)) is False
    assert _run(ent._confirm_ac_switch((None, "2026-12-23 10:00:00"), True)) is False
    assert _run(ent._confirm_ac_switch((False, ""), True)) is False


def test_confirm_requires_state_flip_after_refresh():
    """回读值仍是旧状态 → 不确认。"""
    ent = _Ent(_vss("0", "2026-12-23 10:00:00"), _vss("0", "2026-12-23 10:00:10"))
    assert _run(ent._confirm_ac_switch((False, "2026-12-23 10:00:00"), True)) is False


def test_confirm_requires_update_success():
    ent = _Ent(_vss("0", "2026-12-23 10:00:00"),
               _vss("1", "2026-12-23 10:00:10"), ok=False)
    assert _run(ent._confirm_ac_switch((False, "2026-12-23 10:00:00"), True)) is False


def test_confirm_swallows_refresh_error():
    class _Boom:
        def __init__(self):
            self.data = {"vss": _vss("0", "2026-12-23 10:00:00")}
            self.last_update_success = True

        async def async_request_refresh(self):
            raise RuntimeError("boom")

    ent = object.__new__(_Ent)
    ent.coordinator = _Boom()
    assert _run(_confirm(ent, (False, "2026-12-23 10:00:00"), True)) is False


def test_confirm_text_float_form_still_confirms():
    """`ac_on` 是文本浮点（"0.00" → "1.00"）时旧实现读不出 before → 恒失败。"""
    ent = _Ent(_vss("0.00", "2026-12-23 10:00:00"), _vss("1.00", "2026-12-23 10:00:10"))
    assert _run(ent._confirm_ac_switch((False, "2026-12-23 10:00:00"), True)) is True


# ---------- ④ 源码守卫 ----------

def _no_doc(node: ast.AST) -> str:
    """去掉 docstring 的源码片段（docstring 里会引用旧写法/旧字面）。"""
    node = ast.parse(ast.unparse(node)).body[0]
    body = node.body
    if (body and isinstance(body[0], ast.Expr)
            and isinstance(body[0].value, ast.Constant)
            and isinstance(body[0].value.value, str)):
        node.body = body[1:]
    return ast.unparse(ast.fix_missing_locations(node))


def test_sample_uses_single_flag_implementation():
    body = _no_doc(_method(_CLS, "_ac_switch_sample"))
    assert "_ac_on_state(" in body, "回读采样必须走读侧唯一实现"
    assert "isinstance" in body, "非 dict 信号必须前置挡掉"
    for literal in ('"TRUE"', '"ON"', '"1.0"'):
        assert literal not in body, f"白名单字面 {literal} 又在 climate 里出现"


def test_confirm_uses_seconds_not_raw_strings():
    body = _no_doc(_method(_CLS, "_confirm_ac_switch"))
    assert "signal_seconds(before_ts)" in body
    assert "signal_seconds(timestamp)" in body
    assert not re.search(r"(timestamp|after_at)\s*>\s*(before_ts|before_at)\b.*", body) or (
        "after_at > before_at" in body)
    assert not re.search(r"\btimestamp\s*>\s*before_ts", body), "原始串比较必须消失"


def test_module_imports_signal_seconds_from_flag_values():
    assert "from .flag_values import" in SRC
    imported = re.search(r"from \.flag_values import ([^\n]+)", SRC)
    assert imported is not None
    assert "signal_seconds" in imported.group(1)


def test_single_definition_of_ac_on_state():
    count = sum(
        1 for node in ast.walk(TREE)
        if isinstance(node, ast.FunctionDef) and node.name == "_ac_on_state"
    )
    assert count == 1
