"""档位/枚举文案渲染的码形态归一（自检第 44 轮）。

`rendering.render_value` 里四处档位/枚举文案原先写

    int(val) if str(val).isdigit() else -1

只认**纯数字字符串**。服务端同一份 JSON 里既有 `1` 也有 `1.0` / `"1.0"`
（第 39/40/42 轮已各自实证过 `.0` 形态），于是 `str(1.0)`＝`"1.0"` →
isdigit 为假 → 落进 `.get(-1, val)` 兜底，把原始 `1.0` 当状态输出。

本文件锁死改后的口径：
  · 数字/数字串（含 `.0`、正负号、两侧空格）→ 映射表文案
  · bool / None / 认不出（`"N/A"`）/ 非整数小数（`1.5`）→ **原样返回**
  · 表里没有的码（`5`）→ 原样返回（不擅自 unknown）
"""

import ast
import re
from pathlib import Path

import pytest

from rendering import render_value

RENDERING = Path(__file__).resolve().parents[1] / "custom_components" / "lixiang_auto" / "rendering.py"

SEAT = [f"seat_{k}_{kind}" for k in ("fl", "fr", "sl", "sr", "tl", "tr", "sm", "tm")
        for kind in ("heat", "vent")]


@pytest.mark.parametrize("key", SEAT)
@pytest.mark.parametrize("val,expect", [
    (0, "关"),
    (0.0, "关"),
    ("0", "关"),
    ("0.0", "关"),
    (" 0 ", "关"),
    (1, "低"),
    (1.0, "低"),
    ("1", "低"),
    ("1.0", "低"),
    (" 1 ", "低"),
    ("+1", "低"),
    (2, "中"),
    (2.0, "中"),
    ("2.0", "中"),
    (3, "高"),
    (3.0, "高"),
    ("3.0", "高"),
])
def test_seat_level_forms(key, val, expect):
    assert render_value(key, val, {"value": val}, {}) == expect


@pytest.mark.parametrize("key", ["seat_fl_heat", "seat_tr_vent"])
@pytest.mark.parametrize("val", [None, True, False, "N/A", "", " ", 5, "5.0", 1.5, "1.5", ["1"]])
def test_seat_level_passthrough(key, val):
    """认不出的形态保持旧行为：原样返回，不擅自改成 unknown。"""
    assert render_value(key, val, {"value": val}, {}) == val


@pytest.mark.parametrize("val,expect", [
    (0, "未预约"),
    (0.0, "未预约"),
    ("0.0", "未预约"),
    (1, "已预约"),
    (1.0, "已预约"),
    ("1.0", "已预约"),
    (" 1 ", "已预约"),
    (2, "充电中"),
    (2.0, "充电中"),
    ("2.0", "充电中"),
])
def test_scheduled_charge_state_forms(val, expect):
    assert render_value("scheduled_charge_state", val, {"value": val}, {}) == expect


@pytest.mark.parametrize("val", [None, True, "N/A", "", 3, "3.0", 1.5, "1.5"])
def test_scheduled_charge_state_passthrough(val):
    assert render_value("scheduled_charge_state", val, {"value": val}, {}) == val


@pytest.mark.parametrize("val,expect", [
    (0, "关闭"),
    (0.0, "关闭"),
    ("0.0", "关闭"),
    ("0", "关闭"),
    (1, "打开"),
    (1.0, "打开"),
    ("1.0", "打开"),
    (" 1 ", "打开"),
])
def test_sunshade_forms(val, expect):
    assert render_value("sunshade", val, {"value": val}, {}) == expect


@pytest.mark.parametrize("val", [None, True, False, "N/A", "", 2, "2.0"])
def test_sunshade_passthrough(val):
    assert render_value("sunshade", val, {"value": val}, {}) == val


# ---------------------------------------------------------------- 源码守卫

def _source() -> str:
    return RENDERING.read_text(encoding="utf-8")


def _render_body() -> str:
    src = _source()
    start = src.index("def render_value(")
    end = src.find("\ndef ", start + 10)
    return src[start:end if end > 0 else len(src)]


def _code_lines(src: str) -> list[str]:
    return [ln.split("#", 1)[0] for ln in src.splitlines()]


def test_no_isdigit_code_detection_in_render_value():
    """不许再用 `str(val).isdigit()` 当「是不是数字」的判据。"""
    for line in _code_lines(_render_body()):
        # `due.isdigit()`（保养到期日那支）是另一回事：它判的是 8 位日期串，
        # 不是「信号值是不是数字码」。这里只禁 `str(val).isdigit()` 这类用法。
        assert not re.search(r"\(val\)\.isdigit\(", line), line.strip()
        assert not re.search(r"str\(\s*val\s*\)\.isdigit", line), line.strip()


def test_branches_use_code_helpers():
    body = _render_body()
    assert body.count("_code_text(") == 4, "四处档位/枚举文案都要走 _code_text"
    for name in ("_SEAT_LEVEL_TEXT", "_SCHEDULED_CHARGE_TEXT", "_SUNSHADE_TEXT"):
        assert name in body, name


def test_helpers_defined_and_pure():
    tree = ast.parse(_source())
    names = [n.name for n in tree.body if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef))]
    assert "_code_int" in names and "_code_text" in names


def test_code_int_contract():
    """`_code_int` 的口径：bool 不认、非整数小数不认、其余数字形态都认。"""
    tree = ast.parse(_source())
    fn = next(n for n in tree.body if isinstance(n, ast.FunctionDef) and n.name == "_code_int")
    ns = {"math": __import__("math"), "object": object}
    exec(compile(ast.Module(body=[fn], type_ignores=[]), "<code_int>", "exec"), ns)
    code_int = ns["_code_int"]

    assert code_int(1) == 1
    assert code_int(1.0) == 1
    assert code_int("1") == 1
    assert code_int("1.0") == 1
    assert code_int(" 1 ") == 1
    assert code_int("+1") == 1
    assert code_int("-1") == -1
    assert code_int("01") == 1
    assert code_int(0) == 0
    for bad in (None, True, False, "", " ", "N/A", 1.5, "1.5", [1], {"a": 1},
                float("nan"), float("inf"), "nan", "inf"):
        assert code_int(bad) is None, bad


def test_mapping_tables_match_app_text():
    src = _source()
    for frag in (
        "_SEAT_LEVEL_TEXT = {0: \"关\", 1: \"低\", 2: \"中\", 3: \"高\"}",
        "_SCHEDULED_CHARGE_TEXT = {0: \"未预约\", 1: \"已预约\", 2: \"充电中\"}",
        "_SUNSHADE_TEXT = {0: \"关闭\", 1: \"打开\"}",
    ):
        assert re.search(re.escape(frag), src), frag
