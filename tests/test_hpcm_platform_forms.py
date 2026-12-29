"""Hpcm 数值形态归一 —— 自检第 39 轮.

问题：同一份 `Vehicle.HU.Diag.Hpcm` 被三处各自解析，只有一处做了数值归一：

  · `li_api._platform_from_vss` —— 2026-12-23 已容错 `"6.0"` / `6` / `" 6 "`；
  · `VehicleHpcm.hmi_platform` —— 原先 `str(raw or "0")`，`"1.0"` 原样返回；
  · `frunk_polarity.frunk_is_closed` —— 原先裸 `str(...) == "1"`。

JSON 经 `json.loads` 之后数字是 int/float（`6.0` / `0.0`），字符串形态也可能出现
`"1.0"`（与 `_platform_from_vss` 记录的同源）。于是：

  ① 8797 车（`hmi_platform` = `"1.0"`）被判成「非 8797」→ 前备箱状态极性走
     旧映射（1=关、0=开）→ **开着的箱盖显示「已关闭」**；诊断里的 SS3/SS4 也报反。
  ② `VehicleHpcm.has()` 用 `str(v) not in ("", "0")` 判「有没有这件硬件」，
     `str(0.0)` = `"0.0"` **不等于** `"0"` ⇒ `hc_frunk` = 0.0 的车（无前备箱）
     仍被建出前备箱实体（永远 unknown）—— 与 2026-09-27 修过的那次同类。

本文件锁定：平台代号与硬件标志一律走 `flag_values`，不再各自为政。
"""
from __future__ import annotations

import ast
import json
import re
import types
from pathlib import Path

import pytest

try:
    from flag_values import coerce_flag_number, normalize_code
except ImportError:  # 旧版（第 38 轮及以前）没有这个唯一实现 → 回落「裸 str」桩
    from flag_values import coerce_flag_number

    def normalize_code(val: object) -> str:
        """旧行为：不做数值形态归一（让行为用例如实变红，而不是收集阶段报错）。"""
        return "" if val is None else str(val).strip()

from tests.test_hmi_platform_mesh import li_api  # noqa: F401 —— 复用其加载 fixture

_INTEG = Path(__file__).resolve().parent.parent / "custom_components" / "lixiang_auto"
_HPCM = _INTEG / "vehicle_hpcm.py"
_FRUNK = _INTEG / "frunk_polarity.py"
_LIAPI = _INTEG / "li_api.py"


# ---------------------------------------------------------------- 加载被测模块


def _load_hpcm():
    """加载 vehicle_hpcm（隔离 HA/包上下文；仿 tests/test_vehicle_hpcm.py）。"""
    src = _HPCM.read_text(encoding="utf-8")
    src = src.replace("from .const import LOGGER_NAME", 'LOGGER_NAME = "t"')
    mod = types.ModuleType("hpcm_forms_test")
    exec(compile(src, "vehicle_hpcm.py", "exec"), mod.__dict__)
    return mod


from frunk_polarity import frunk_is_closed  # noqa: E402 —— 顶层模块（conftest 已加路径）

vc = _load_hpcm()


# ---------------------------------------------------------------- 源码工具


def _body_only(node) -> str:
    """去掉 docstring 后的函数/属性源码（注释与说明串不参与守卫）。"""
    body = list(node.body)
    if body and isinstance(body[0], ast.Expr) and isinstance(
            getattr(body[0], "value", None), ast.Constant) and isinstance(
            body[0].value.value, str):
        body = body[1:]
    return ast.unparse(ast.Module(body=body, type_ignores=[]))


def _func_src(path: Path, name: str) -> str:
    tree = ast.parse(path.read_text(encoding="utf-8"))
    for node in tree.body:
        if isinstance(node, ast.FunctionDef) and node.name == name:
            return _body_only(node)
    raise AssertionError(f"{path.name} 里没有 {name}")


def _method_src(path: Path, cls: str, name: str) -> str:
    tree = ast.parse(path.read_text(encoding="utf-8"))
    for node in ast.walk(tree):
        if isinstance(node, ast.ClassDef) and node.name == cls:
            for sub in node.body:
                if isinstance(sub, (ast.FunctionDef, ast.AsyncFunctionDef)) and sub.name == name:
                    return _body_only(sub)
    raise AssertionError(f"{cls} 里没有 {name}")


# ---------------------------------------------------------------- normalize_code


class TestNormalizeCode:
    @pytest.mark.parametrize("raw,expect", [
        ("1", "1"), (1, "1"), (" 1 ", "1"), ("1.0", "1"), (1.0, "1"),
        ("6", "6"), (6, "6"), ("6.0", "6"), (6.0, "6"),
        ("0", "0"), ("0.0", "0"), (0.0, "0"),
        ("24", "24"),
    ])
    def test_numeric_forms(self, raw, expect):
        assert normalize_code(raw) == expect

    @pytest.mark.parametrize("raw", ["", "  ", None, "1e0", "-1", "N/A", "中文串", True, False, [1], {"a": 1}])
    def test_unrecognised_returns_empty(self, raw):
        assert normalize_code(raw) == "", "认不出就必须返回空串，不能猜成 0 或 1"

    def test_bool_is_not_a_code(self):
        """bool 是 int 的子类，`str(True)` 不是数字 —— 不能归成 "1"。"""
        assert normalize_code(True) == ""


# ---------------------------------------------------------------- VehicleHpcm


class TestHpcmPlatform:
    @pytest.mark.parametrize("raw,expect", [
        ("1", "1"), ("1.0", "1"), (1, "1"), (1.0, "1"), (" 1 ", "1"),
        ("6", "6"), ("6.0", "6"), (6.0, "6"),
        ("0", "0"), ("", "0"), (None, "0"), ("1e0", "0"), ("N/A", "0"),
    ])
    def test_hmi_platform_normalised(self, raw, expect):
        hpcm = vc.parse_hpcm_value({"hmi_platform": raw})
        assert hpcm.hmi_platform == expect

    def test_ss4_true_for_float_form(self):
        """`"1.0"` 的 8797 车必须判成 SS4（原先判 SS3）。"""
        assert vc.parse_hpcm_value({"hmi_platform": "1.0"}).is_ss4() is True
        assert vc.parse_hpcm_value({"hmi_platform": "1"}).is_ss4() is True
        assert vc.parse_hpcm_value({"hmi_platform": "6"}).is_ss4() is False
        assert vc.parse_hpcm_value({"hmi_platform": 6}).is_ss4() is False

    def test_ss4_false_when_missing(self):
        assert vc.parse_hpcm_value({}).is_ss4() is False

    def test_json_string_form(self):
        raw = json.dumps({"hmi_platform": "1.0", "hc_frunk": "1"})
        assert vc.parse_hpcm_value(raw).hmi_platform == "1"


class TestHpcmHas:
    @pytest.mark.parametrize("raw", ["0", 0, 0.0, "0.0", False, ""])
    def test_zero_forms_are_false(self, raw):
        hpcm = vc.parse_hpcm_value({"hc_frunk": raw})
        assert hpcm.has("hc_frunk") is False, f"{raw!r} 不能被当成「有硬件」"

    @pytest.mark.parametrize("raw", ["1", 1, 1.0, "1.0", " 1 ", "on", True, "2"])
    def test_nonzero_forms_are_true(self, raw):
        hpcm = vc.parse_hpcm_value({"hc_frunk": raw})
        assert hpcm.has("hc_frunk") is True

    def test_missing_field_is_false(self):
        assert vc.parse_hpcm_value({"hc_psd": "0"}).has("hc_frunk") is False

    def test_unavailable_is_false(self):
        assert vc.parse_hpcm_value(None).has("hc_frunk") is False

    def test_unrecognised_keeps_legacy_rule(self):
        """非数字脏值仍按旧口径（非空且非 "0" 即视为有），行为不变。"""
        assert vc.parse_hpcm_value({"hc_frunk": "N/A"}).has("hc_frunk") is True

    def test_supported_and_unsupported_agree_on_float_zero(self):
        """`supported_features` / `unsupported_features` 必须对 0.0 给同一结论。"""
        hpcm = vc.parse_hpcm_value({"hc_frunk": 0.0, "hc_psd": "1", "hc_car_refrigeratory": 1.0})
        assert "前备箱" not in hpcm.supported_features()
        assert "前备箱" in hpcm.unsupported_features()
        assert "冰箱" in hpcm.supported_features()
        assert "滑门" in hpcm.supported_features() or "电动侧门" in hpcm.supported_features()

    def test_l9_with_float_flags(self):
        raw = {"hmi_platform": 1.0, "hc_frunk": 1.0, "hc_car_refrigeratory": 1.0,
               "hc_psd": 0.0}
        hpcm = vc.parse_hpcm_value(raw)
        assert hpcm.hmi_platform == "1"
        assert hpcm.has("hc_frunk") is True
        assert hpcm.has("hc_psd") is False


# ---------------------------------------------------------------- 前备箱极性


class TestFrunkForms:
    def test_float_platform_one_uses_official_mapping(self):
        """`"1.0"` 与 `"1"` 必须同口径：0=关、>0=开。"""
        assert frunk_is_closed(0, "1.0") is True
        assert frunk_is_closed(1, "1.0") is False
        assert frunk_is_closed(2, "1.0") is False
        assert frunk_is_closed(0, " 1 ") is True
        assert frunk_is_closed(1.0, 1.0) is False
        assert frunk_is_closed(0, 1) is True

    def test_open_frunk_not_reported_closed(self):
        """核心回归：8797 + 小数形态平台，箱盖开着（值 1）不能显示「已关闭」。"""
        assert frunk_is_closed(1, "1.0") is False

    def test_float_other_platform_keeps_legacy(self):
        assert frunk_is_closed(1, "6.0") is True
        assert frunk_is_closed(0, 6.0) is False
        assert frunk_is_closed(1, 6) is True

    def test_unknown_still_not_guessed(self):
        assert frunk_is_closed(None, "1.0") is None
        assert frunk_is_closed(-1, "1.0") is None
        assert frunk_is_closed("bad", "1.0") is None
        assert frunk_is_closed(2, "6.0") is None

    def test_unparsable_platform_falls_back_to_legacy(self):
        """平台代号认不出时仍走旧映射（与改动前一致），不崩。"""
        assert frunk_is_closed(1, "N/A") is True
        assert frunk_is_closed(1, None) is True


# ---------------------------------------------------------------- li_api 复用


class TestLiApiPlatform:
    def _call(self, li_api_mod, value):
        vss = {"hu_diag": {"value": json.dumps({"hmi_platform": value})}}
        return li_api_mod.LiApiClient._platform_from_vss(vss)

    def test_float_form(self, li_api):
        assert self._call(li_api, "1.0") == "1"
        assert self._call(li_api, 6.0) == "6"
        assert self._call(li_api, 1) == "1"

    def test_garbage_and_missing(self, li_api):
        assert self._call(li_api, "1e0") == ""
        assert self._call(li_api, None) == ""
        assert li_api.LiApiClient._platform_from_vss({}) == ""

    def test_same_result_as_vehicle_hpcm(self, li_api):
        """三条读取路径对同一份 Hpcm 必须给出同一个平台代号。"""
        for raw in ("1", "1.0", 1, 1.0, "6", "6.0", 6.0):
            assert self._call(li_api, raw) == vc.parse_hpcm_value(
                {"hmi_platform": raw}).hmi_platform


# ---------------------------------------------------------------- 源码守卫


class TestSourceGuards:
    def test_flag_values_defines_single_normalizer(self):
        text = (_INTEG / "flag_values.py").read_text(encoding="utf-8")
        assert "def normalize_code" in text

    def test_vehicle_hpcm_uses_helpers(self):
        plat_src = _method_src(_HPCM, "VehicleHpcm", "hmi_platform")
        assert re.search(r'normalize_code\(self\._raw\.get\(["\']hmi_platform["\']\)\)',
                         plat_src), "hmi_platform 必须走唯一归一"
        assert "str(" not in plat_src, "不应再留裸 str() 兜底"
        has_src = _method_src(_HPCM, "VehicleHpcm", "has")
        assert "coerce_flag_number(" in has_src, "has() 必须归一后再判 0"

    def test_frunk_compares_normalised_code(self):
        body = _func_src(_FRUNK, "frunk_is_closed")
        assert re.search(r'normalize_code\(hmi_platform\) == ["\']1["\']', body), \
            "frunk 必须先归一平台代号再比 \"1\""
        assert not re.search(r'str\(hmi_platform', body), "仍有裸 str(platform) 比较"

    def test_li_api_has_no_inline_platform_normalisation(self):
        src = _method_src(_LIAPI, "LiApiClient", "_platform_from_vss")
        assert "normalize_code(" in src, "应复用 flag_values 的唯一实现"
        assert 'endswith(".0")' not in src, "不应再留一份内联归一"
