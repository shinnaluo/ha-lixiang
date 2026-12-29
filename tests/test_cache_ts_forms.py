"""落盘缓存时间戳（`saved_at`）的归一与年龄判定 —— 自检第 54 轮。

三处消费方（`task_dict.is_stale` / `task_dict.describe` /
`vehicle_role.load_cached_vehicle`）原来都用 `isinstance(ts, (int, float))`
判「有没有时间戳」，然后直接 `time.time() - ts`。这个写法在两件事上会给出
**与注释相反的**答案：

* `json.load` 认 `NaN` 字面量 → `isinstance` 通过，而 `time.time() - nan`
  恒为 False ⇒ 缓存**永不刷新**（任务字典冻结、车辆信息永久命中）；
* 毫秒形态 / 时钟跳到未来的值 → 差值恒负 ⇒ 同样永不刷新。

外加 `describe` 里 `time.localtime(nan)` 直接抛 ValueError、`bool` 当 1970 年、
数字字符串却报「未知」。这里把判定统一到 `flag_values.timestamp_seconds()`。
"""
from __future__ import annotations

import ast
import json
import math
import re
import time
from pathlib import Path

import pytest

try:
    from flag_values import timestamp_seconds
except ImportError:  # pragma: no cover - 回退反证用：旧版 flag_values 没有该助手
    def timestamp_seconds(val, now=None):  # type: ignore[no-redef]
        """旧口径：`isinstance(ts, (int, float))` 直接当时戳（NaN / 毫秒放行）。"""
        if isinstance(val, (int, float)):
            return float(val)
        return None

import task_dict as td
import vehicle_role as vr


# ── 纯函数：timestamp_seconds ─────────────────────────────────────────
NOW = 1_700_000_000.0


@pytest.mark.parametrize(("raw", "expect"), [
    # 正常形态
    (1_700_000_000, 1_700_000_000.0),
    (1_699_999_000.0, 1_699_999_000.0),
    (1_699_999_000.5, 1_699_999_000.5),
    ("1700000000", 1_700_000_000.0),
    (" 1700000000 ", 1_700_000_000.0),
    ("1699999000.0", 1_699_999_000.0),
    ("1699999000.00", 1_699_999_000.0),
    # 缺失 / 不可信
    (None, None),
    (True, None),                 # bool 是 int 子集 → 1970 年，无意义
    (False, None),
    ("", None),
    ("   ", None),
    ("N/A", None),
    ("2026-12-27", None),
    (float("nan"), None),
    (float("inf"), None),
    (float("-inf"), None),
    (0, None),
    (-1, None),
    ("0", None),
    ("-1700000000", None),
    # 未来（含毫秒形态 / 时钟跳错）
    (NOW + 86401, None),          # 超过 now+1 天
    (NOW + 86400, NOW + 86400),   # 一天容忍边界内仍接受
    (1_735_678_901_000, None),    # 毫秒形态 → 远超 now
    ("1735678901000", None),
    ([1700000000], None),
    ({"saved_at": 1700000000}, None),
])
def test_timestamp_seconds_matrix(raw, expect):
    got = timestamp_seconds(raw, now=NOW)
    if expect is None:
        assert got is None, f"{raw!r} 应判不可信，实得 {got!r}"
    else:
        assert got == pytest.approx(expect), f"{raw!r} → {got!r}，期望 {expect!r}"


def test_timestamp_seconds_default_now():
    """不传 now 时按当前时间判定 —— 一天前的时间戳必须能用。"""
    ts = time.time() - 86400 * 3
    assert timestamp_seconds(int(ts)) == pytest.approx(int(ts))
    assert timestamp_seconds(time.time() + 86400 * 365) is None
    assert timestamp_seconds("1735678901000") is None


def test_timestamp_seconds_returns_float():
    """返回值统一是 float（`localtime` / 差值运算都按秒处理）。"""
    for raw in (1_700_000_000, "1700000000"):
        got = timestamp_seconds(raw, now=NOW)
        assert isinstance(got, float)


# ── task_dict.is_stale ────────────────────────────────────────────────
def test_is_stale_without_timestamp_is_true():
    assert td.is_stale({}) is True
    assert td.is_stale({"saved_at": None}) is True
    assert td.is_stale({"saved_at": ""}) is True


@pytest.mark.parametrize("bad", [
    float("nan"), float("inf"), float("-inf"), True, False, 0, -5, "abc",
    "0", 1_735_678_901_000, "1735678901000",
])
def test_is_stale_untrustworthy_is_true(bad):
    """不可信时间戳一律按陈旧处理（宁可多拉一次），不是「永不刷新」。"""
    assert td.is_stale({"saved_at": bad}) is True


def test_is_stale_valid_timestamp_respects_age():
    now = time.time()
    assert td.is_stale({"saved_at": int(now)}) is False
    assert td.is_stale({"saved_at": int(now - 6 * 86400)}) is False
    assert td.is_stale({"saved_at": int(now - 8 * 86400)}) is True
    # 字符串形态也是「时间可读」，不再被当成无时间戳
    assert td.is_stale({"saved_at": str(int(now))}) is False


def test_is_stale_custom_max_days():
    now = int(time.time())
    data = {"saved_at": now - 2 * 86400}
    assert td.is_stale(data, max_days=3) is False
    assert td.is_stale(data, max_days=1) is True


# ── task_dict.describe ────────────────────────────────────────────────
def _dict_with(saved_at):
    return {
        "saved_at": saved_at,
        "conditions": [{"classification": "C", "items": [{"type": "Time"}]}],
        "actions": [{"classification": "A", "items": [{"type": "Delay"}, {"type": "X"}]}],
    }


def test_describe_valid_timestamp_shows_date():
    now = int(time.time())
    text = td.describe(_dict_with(now))
    assert text.startswith("1 分类/1 条件 · 1 分类/2 动作 · 拉取于 ")
    assert time.strftime("%Y-%m-%d", time.localtime(now)) in text


@pytest.mark.parametrize("bad", [
    float("nan"), float("inf"), True, False, "abc", "", 1_735_678_901_000,
])
def test_describe_untrustworthy_is_unknown_without_raising(bad):
    """NaN / 毫秒 / bool 不能再让 `localtime` 抛异常（原来会 ValueError / 1970 年）。"""
    text = td.describe(_dict_with(bad))
    assert "未知" in text
    assert "1970" not in text
    assert "56971" not in text


def test_describe_string_timestamp_shows_date():
    now = int(time.time())
    text = td.describe(_dict_with(str(now)))
    assert "未知" not in text
    assert time.strftime("%Y-%m-%d", time.localtime(now)) in text


def test_describe_none_data():
    assert td.describe(None) == "未获取"


# ── vehicle_role.load_cached_vehicle ─────────────────────────────────
def _write_cache(dir_path: Path, payload) -> None:
    path = Path(vr.cache_path(str(dir_path)))
    path.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")


VEHICLE = {"vin": "TESTVIN0000000001", "modelId": "L8"}


def test_vehicle_cache_valid(tmp_path):
    now = int(time.time())
    _write_cache(tmp_path, {"saved_at": now, "vehicle": VEHICLE})
    assert vr.load_cached_vehicle(str(tmp_path)) == VEHICLE


@pytest.mark.parametrize("bad", [
    None, "", "abc", float("nan"), float("inf"), True, 0, -1,
    1_735_678_901_000, "1735678901000",
])
def test_vehicle_cache_untrustworthy_falls_back(tmp_path, bad):
    """不可信时间戳 → 返回 None（调用方转联网），不是「永久命中坏缓存」。"""
    _write_cache(tmp_path, {"saved_at": bad, "vehicle": VEHICLE})
    assert vr.load_cached_vehicle(str(tmp_path)) is None


def test_vehicle_cache_nan_json_literal(tmp_path):
    """`json.load` 认 `NaN` 字面量 —— 这是坏缓存最真实的来源。"""
    path = Path(vr.cache_path(str(tmp_path)))
    path.write_text('{"saved_at": NaN, "vehicle": {"vin": "X", "modelId": "L8"}}',
                    encoding="utf-8")
    assert math.isnan(json.loads(path.read_text(encoding="utf-8"))["saved_at"])
    assert vr.load_cached_vehicle(str(tmp_path)) is None


def test_vehicle_cache_expired(tmp_path):
    _write_cache(tmp_path, {"saved_at": int(time.time()) - 8 * 86400, "vehicle": VEHICLE})
    assert vr.load_cached_vehicle(str(tmp_path)) is None


def test_vehicle_cache_missing_file(tmp_path):
    assert vr.load_cached_vehicle(str(tmp_path)) is None
    assert vr.load_cached_vehicle("") is None


# ── 源码守卫：旧写法不得回潮 ─────────────────────────────────────────
INTEGRATION = Path(__file__).resolve().parent.parent / "custom_components" / "lixiang_auto"


def _strip_docstring(func: ast.AST) -> ast.AST:
    """去掉 docstring：注释/说明里提到旧写法不该算「代码里还在用」。"""
    body = list(getattr(func, "body", []))
    if (body and isinstance(body[0], ast.Expr)
            and isinstance(getattr(body[0], "value", None), ast.Constant)
            and isinstance(body[0].value.value, str)):
        func.body = body[1:] or [ast.Pass()]
    return func


def _body(func: ast.AST) -> str:
    return ast.unparse(_strip_docstring(func))


TS_ISINSTANCE = re.compile(r"isinstance\([^,]+,\s*\(\s*int\s*,\s*float\s*\)\s*\)")


def _find(nodes, name):
    for node in ast.walk(nodes):
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) and node.name == name:
            yield node


@pytest.mark.parametrize(("filename", "func"), [
    ("task_dict.py", "is_stale"),
    ("task_dict.py", "describe"),
    ("vehicle_role.py", "load_cached_vehicle"),
])
def test_no_raw_isinstance_timestamp_check(filename, func):
    """三处都必须走 `timestamp_seconds()`；旧 `isinstance(ts, (int, float))` 不得回潮。"""
    tree = ast.parse((INTEGRATION / filename).read_text(encoding="utf-8"))
    found = list(_find(tree, func))
    assert len(found) == 1, f"{filename}::{func} 应恰好一处定义，实得 {len(found)}"
    src = _body(found[0])
    assert "timestamp_seconds" in src, f"{filename}::{func} 未使用 timestamp_seconds"
    assert not TS_ISINSTANCE.search(src), \
        f"{filename}::{func} 仍在用 isinstance(ts, (int, float)) 判时间戳"


def test_saved_at_only_read_via_helper():
    """`saved_at` 的读取点不得绕过归一助手（防止新增第四处裸读）。"""
    offenders = []
    for rel in ("task_dict.py", "vehicle_role.py"):
        tree = ast.parse((INTEGRATION / rel).read_text(encoding="utf-8"))
        for node in ast.walk(tree):
            if not isinstance(node, ast.Subscript):
                continue
            if "saved_at" not in ast.unparse(node):
                continue
            # 写入点（save 里落 `saved_at`）不算读取；只盯读侧
            if not isinstance(node.ctx, ast.Load):
                continue
            # 只允许出现在 timestamp_seconds(...) 实参里
            offenders.append((rel, node.lineno))
    assert not offenders, offenders


def test_helper_is_pure_and_importable():
    """助手必须在纯函数模块里（`flag_values` 无 HA 依赖），三处共用一份实现。"""
    src = (INTEGRATION / "flag_values.py").read_text(encoding="utf-8")
    tree = ast.parse(src)
    assert [f.name for f in _find(tree, "timestamp_seconds")], "flag_values 缺 timestamp_seconds"
    assert "homeassistant" not in src
