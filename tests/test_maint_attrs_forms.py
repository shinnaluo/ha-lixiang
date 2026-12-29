"""保养项属性的**数值形态**鲁棒性（自检第 42 轮）。

## 背景

`Vehicle.Carcenter.Maintain.*` 每项 JSON 里的数值有三种形态同时存在：

    · JSON 整数      12
    · JSON 浮点      12.0 / 27388800000.0（服务端偶发）
    · 字符串         "12" / "12.0" / "20270719.0"

旧实现的四处换算各自只认一种形态：

| 字段 | 旧写法 | 后果 |
| --- | --- | --- |
| `maintainLeftDays` | `float(v)` | `True` → 1 毫秒 → 显示「0 天」 |
| `maintainDueDate` | `str(v).strip()` + `isdigit()` | `20270719.0` → 长度 10 → 到期日整条消失 |
| `maintenanceValid` | `str(v) in ("1","True","true")` | `1.0` / `"1.0"` / `" true "` → 明明 App 显示，属性却写「否」；认不出的 `"N/A"` 也被断言成「否」（对用户撒谎） |
| `periodMonth` / `periodMileage` | `int(v)` | `"12.0"` 抛 ValueError 被 `continue` 吞掉 → 「保养周期月数 / 里程」静默消失，卡片少一行无任何提示 |

修法：三个纯助手（`_maint_num` / `_maint_code` / `_maint_flag`）分别走浮点、
`flag_values.normalize_code`（第 39 轮的唯一实现）、`flag_values.as_flag`；
认不出的值**跳过该属性**而不是写一个错的值。

## 测试怎么加载代码

沿用 `tests/test_maint_attrs.py` 的做法：从 `sensor.py` 切出
`_MAINT_FIELDS` → `_mk` 之间的源码裸 `exec`（避开 HA 依赖链）。
注意切出来的片段里三个助手不能用 `Any` 标注 —— 片段没有
`from __future__ import annotations`，注解会在函数定义时求值。
"""

from __future__ import annotations

import ast
import re
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
SENSOR = ROOT / "custom_components" / "lixiang_auto" / "sensor.py"


def _slice() -> str:
    src = SENSOR.read_text(encoding="utf-8")
    return src[src.index("_MAINT_FIELDS: tuple"):src.index("def _mk(key, spec):")]


def _load():
    ns: dict = {}
    exec(_slice(), ns)  # noqa: S102
    return ns


NS = _load()
MAINT = NS["_maint_attrs"]

# ★ 回落桩：回退 sensor.py 反证时助手不存在，若直接 NS["_maint_flag"] 会在
#   **收集阶段**整模块 KeyError（无法计数）。这里给出「旧实现等价物」，
#   让用例逐个 fail 而不是 import error。
FLAG = NS.get("_maint_flag") or (
    lambda v: True if str(v) in ("1", "True", "true") else False
)
NUM = NS.get("_maint_num") or (
    lambda v: float(v) if v not in (None, "") else None
)
CODE = NS.get("_maint_code") or (lambda v: str(v).strip())


BASE = {
    "name": "增程器小保养",
    "maintainLeftDays": 27388800000,
    "maintainDueDate": 20270719,
    "maintenanceValid": 1,
    "periodMileage": 10000,
    "periodMonth": 12,
    "mileageSource": "engine",
}


def one(key, value):
    return MAINT({**BASE, key: value})


# ── 助手本身 ──────────────────────────────────────────────────────────
class TestHelpers:
    @pytest.mark.parametrize("value, expected", [
        (12, 12.0), (12.0, 12.0), ("12", 12.0), ("12.0", 12.0),
        (" 12.0 ", 12.0), (27388800000, 27388800000.0),
    ])
    def test_num_accepts_numeric_forms(self, value, expected):
        assert NUM(value) == expected

    @pytest.mark.parametrize("value", [True, False, None, "", "abc", "--", [], {}, object()])
    def test_num_rejects_non_numeric(self, value):
        assert NUM(value) is None, f"{value!r} 不应被当成数值"

    def test_num_bool_not_a_duration(self):
        """`True` 曾被 float() 读成 1 毫秒。"""
        assert NUM(True) is None

    @pytest.mark.parametrize("value, expected", [
        (12, "12"), (12.0, "12"), ("12", "12"), ("12.0", "12"),
        (20270719, "20270719"), (20270719.0, "20270719"),
        (" 20270719.0 ", "20270719"),
        ("--", ""), (-1, ""), ("", ""), (None, ""), (True, ""), ("abc", ""),
    ])
    def test_code_forms(self, value, expected):
        assert CODE(value) == expected

    @pytest.mark.parametrize("value, expected", [
        (1, True), (0, False), (1.0, True), (0.0, False),
        ("1", True), ("0", False), ("1.0", True), ("0.0", False),
        (" true ", True), ("false", False), ("on", True), ("off", False),
        (True, True), (False, False),
    ])
    def test_flag_forms(self, value, expected):
        assert FLAG(value) is expected

    @pytest.mark.parametrize("value", ["N/A", "??", None, [], {}, "关闭"])
    def test_flag_unknown_is_none(self, value):
        assert FLAG(value) is None


# ── 是否显示（maintenanceValid）───────────────────────────────────────
class TestMaintenanceValid:
    @pytest.mark.parametrize("value", [1, "1", 1.0, "1.0", True, " true ", "on"])
    def test_shown(self, value):
        assert one("maintenanceValid", value).get("是否显示") == "是"

    @pytest.mark.parametrize("value", [0, "0", 0.0, "0.0", False, "false", "off"])
    def test_hidden(self, value):
        assert one("maintenanceValid", value).get("是否显示") == "否"

    @pytest.mark.parametrize("value", ["N/A", "??", [], {}])
    def test_unknown_omitted_not_guessed_false(self, value):
        """认不出的值不写该属性 —— 旧实现一律写「否」，等于对用户撒谎。"""
        assert "是否显示" not in one("maintenanceValid", value)


# ── 保养周期（periodMonth / periodMileage）─────────────────────────────
class TestPeriod:
    @pytest.mark.parametrize("value, expected", [
        (12, 12), (12.0, 12), ("12", 12), ("12.0", 12), (" 12.0 ", 12),
    ])
    def test_month_kept_as_int(self, value, expected):
        """`"12.0"` 旧实现抛 ValueError 被吞 → 属性消失；且不许露出 "12.0"。"""
        a = one("periodMonth", value)
        assert a["保养周期月数"] == expected
        assert isinstance(a["保养周期月数"], int)

    @pytest.mark.parametrize("value", [10000, 10000.0, "10000", "10000.0"])
    def test_mileage_kept_as_int(self, value):
        assert one("periodMileage", value)["保养周期里程"] == 10000

    @pytest.mark.parametrize("value", [-2147483647, -1, 0, 2147483647,
                                      "-2147483647", "abc", True, None])
    def test_sentinel_and_junk_skipped(self, value):
        a = one("periodMonth", value)
        assert "保养周期月数" not in a
        assert "保养周期里程" in MAINT({**BASE, "periodMonth": value})


# ── 到期日（maintainDueDate）───────────────────────────────────────────
class TestDueDate:
    @pytest.mark.parametrize("value", [20270719, 20270719.0, "20270719",
                                      "20270719.0", " 20270719.0 "])
    def test_forms(self, value):
        assert one("maintainDueDate", value)["到期日"] == "2027-07-19"

    @pytest.mark.parametrize("value", ["--", 2027071, 0, -1, "abc", True, None])
    def test_invalid_skipped(self, value):
        assert "到期日" not in one("maintainDueDate", value)


# ── 剩余天数（maintainLeftDays）────────────────────────────────────────
class TestLeftDays:
    @pytest.mark.parametrize("value", [27388800000, 27388800000.0,
                                      "27388800000", "27388800000.0"])
    def test_forms(self, value):
        a = one("maintainLeftDays", value)
        assert a["剩余天数"] == "317 天"
        assert a["剩余天数(数值)"] == 317

    @pytest.mark.parametrize("value", [True, False, "abc", None, float("nan"),
                                      -9223372036854775807])
    def test_junk_skipped(self, value):
        a = one("maintainLeftDays", value)
        assert "剩余天数" not in a
        assert "剩余天数(数值)" not in a


# ── 源码守卫：不许再出现「单一形态」写法 ───────────────────────────────
class TestSourceGuards:
    @staticmethod
    def _code_no_doc() -> str:
        """源码切片 → 去注释/去 docstring 的代码。

        ★ 必须这样：docstring 里**故意**写了「旧实现一律 `int(v)`」来说明修的是什么，
          直接子串匹配会命中说明文字。用 ast.unparse（不要用 tokenize.untokenize，
          那会把函数体压扁）。ast.unparse 输出单引号，所以正则要写成引号无关。
        """
        tree = ast.parse(_slice())
        for node in ast.walk(tree):
            if isinstance(node, (ast.Module, ast.FunctionDef, ast.AsyncFunctionDef,
                                 ast.ClassDef)):
                body = node.body
                if (body and isinstance(body[0], ast.Expr)
                        and isinstance(body[0].value, ast.Constant)
                        and isinstance(body[0].value.value, str)):
                    node.body = body[1:] or [ast.Pass()]
        return ast.unparse(tree)

    def test_no_bare_int_or_str_whitelist(self):
        code = self._code_no_doc()
        assert re.search(r"\bint\(v\)", code) is None, "保养项换算又回到单一形态 int(v)"
        assert re.search(r"str\(v\)\s+in\s*\(\s*['\"]1['\"]", code) is None, \
            "是否显示又回到字符串白名单"
        assert re.search(r"\bbool\(", code) is None, "保养项换算不该用 bool()"
        # 必须真的走归一助手
        for helper in ("_maint_num(", "_maint_code(", "_maint_flag("):
            assert code.count(helper) >= 1, f"未调用 {helper}"

    def test_helpers_present(self):
        code = _slice()
        for name in ("_maint_num", "_maint_code", "_maint_flag"):
            assert f"def {name}(value: object)" in code, f"缺助手 {name}"
