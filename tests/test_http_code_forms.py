"""HTTP 响应顶层 `code` 的形态归一（自检第 59 轮）。

问题：成功 / 重登判定全库散成三种写法 —— `code not in (None, 0)`（约 8 处）、
`code == 0`（4 处）、`code in (0, "0")`（1 处），且全是拿**原始值**比较。
同族服务端已实证会回 `"0"` 字符串（`_ensure_task_ok` 的 `in (0, "0")` 就是
为它写的）与 `0.0` 浮点（第 56 轮 LiMesh 回执码、第 58 轮 resultCode 都是）——
这两种形态下 `code == 0` 恒 False，于是：

  · 行程 / 充电 / 驻车照片服务 `ok=False` → 返回裸 envelope 或 `code=0` 错误串；
  · 充电统计聚合把每种充电类型判失败 → `全部充电类型均失败(4/4)`、本月用电量 0；
  · 任务字典接口（`code != 0`）永远拉不到（只能靠本地缓存）；
  · `code == 100105` 的主 Bearer 重登重试不触发（`"100105"` 字符串）。
"""

from __future__ import annotations

import ast
import pathlib

import pytest

from .test_hmi_platform_mesh import _load_li_api

NS = _load_li_api()

OK = NS.response_code_ok
IS_CODE = NS.is_response_code
PARSE_EVENTS = NS._parse_sentinel_events
ENSURE_TASK_OK = NS._ensure_task_ok
API_CLS = NS.LiApiClient
LiApiError = NS.LiApiError
CHARGE_TYPES = NS.CHARGE_TYPE_PREFIX

INTEG = pathlib.Path(__file__).resolve().parents[1] / "custom_components" / "lixiang_auto"
LI_API_SRC = INTEG / "li_api.py"
INIT_SRC = INTEG / "__init__.py"


def _strip_docstrings(src: str) -> str:
    """剥掉 docstring（注释/文档里会写到 `code == 0`，不能算代码）。"""
    tree = ast.parse(src)
    for node in ast.walk(tree):
        if isinstance(node, (ast.Module, ast.ClassDef, ast.FunctionDef,
                             ast.AsyncFunctionDef)):
            body = node.body
            if body and isinstance(body[0], ast.Expr) and isinstance(
                    body[0].value, ast.Constant) and isinstance(
                        body[0].value.value, str):
                node.body = body[1:] or [ast.Pass()]
    return ast.unparse(tree)


# ---------------------------------------------------------------- 成功判定形态
@pytest.mark.parametrize("value,expected", [
    # 整数 / 浮点 / 字符串三种「零」
    (0, True),
    (0.0, True),
    ("0", True),
    ("0.0", True),
    ("0.00", True),
    (" 0 ", True),
    ("\t0\n", True),
    # 缺字段（默认按成功：老接口直接回 data 不带 code）
    (None, True),
    # 非零业务码 / 认不出的占位串 / 空串 / 布尔
    (100105, False),
    ("100105", False),
    ("100105.0", False),
    (1, False),
    (-1, False),
    (200, False),
    ("N/A", False),
    ("SUCCESS", False),
    ("", False),
    (" ", False),
    (True, False),
    (False, False),
    ([], False),
    ({}, False),
])
def test_response_code_ok_forms(value, expected):
    assert OK(value) is expected


def test_missing_not_ok_when_required():
    """缺 code 字段：允许缺字段的调用点按成功，要求必须存在的调用点按失败；
    空串（字段在但值为空）两种口径都算失败（与旧实现一致）。"""
    for value in (None, ""):
        assert OK(value, allow_missing=False) is False
    assert OK(None, allow_missing=True) is True
    assert OK("", allow_missing=True) is False


@pytest.mark.parametrize("value,expected", [
    (100105, True),
    ("100105", True),
    ("100105.0", True),
    (100105.00, True),
    (" 100105 ", True),
    ("100105.5", False),      # 小数部分非零 = 不是这个码
    ("1001050", False),
    (100106, False),
    (None, False),
    ("N/A", False),
])
def test_is_response_code_forms(value, expected):
    assert IS_CODE(value, 100105) is expected


# ------------------------------------------------------------ 真正受影响的调用
def test_sentinel_events_string_zero_is_not_error():
    r = {"code": "0", "data": [{"eventId": "e1", "videoList": '[{"videoFilekey":"k"}]'}]}
    out = PARSE_EVENTS(r)
    assert "error" not in out, out
    assert out["count"] == 1 and out["events"][0]["eventId"] == "e1"


def test_sentinel_events_float_zero_is_not_error():
    out = PARSE_EVENTS({"code": 0.0, "data": []})
    assert out == {"events": [], "count": 0}


@pytest.mark.parametrize("code", [100105, "100105", "N/A", ""])
def test_sentinel_events_real_failure_kept(code):
    out = PARSE_EVENTS({"code": code, "data": []})
    assert "error" in out and "code=" in out["error"]


def test_ensure_task_ok_accepts_string_zero():
    ENSURE_TASK_OK("保存", {"code": "0", "data": {}})
    ENSURE_TASK_OK("保存", {"code": 0.0})
    ENSURE_TASK_OK("保存", {"success": True})


def test_ensure_task_ok_missing_code_is_failure():
    """缺 code 且没有 success 标志 → 仍按失败（别把缺字段当成功）。"""
    with pytest.raises(LiApiError) as err:
        ENSURE_TASK_OK("保存", {"data": {}})
    assert "保存" in str(err.value)


@pytest.mark.parametrize("code", [100105, "100105"])
def test_ensure_task_ok_nonzero_kept(code):
    with pytest.raises(LiApiError) as err:
        ENSURE_TASK_OK("保存", {"code": code})
    assert "100105" in str(err.value)


def _api(**attrs):
    api = object.__new__(API_CLS)
    api._vin = "TESTVIN0000000001"
    for k, v in attrs.items():
        setattr(api, k, v)
    return api


@pytest.mark.parametrize("form", [0, 0.0, "0", "0.0", " 0 "])
def test_charge_stats_all_aggregates_string_zero(form):
    """聚合 4 种类型：任一形态的 0 都必须算成功，否则报「全部 4 种均失败」。"""
    per_type = {
        1: {"code": form, "data": [{"year": 2026, "month": 12,
                                   "chargingTimes": 2, "chargingCapacity": 30.5}]},
        2: {"code": form, "data": [{"year": 2026, "month": 12,
                                   "chargingTimes": 3, "chargingCapacity": 20.0}]},
        3: {"code": form, "data": []},
        4: {"code": form, "data": []},
    }
    api = _api()
    api.get_charge_monthly_stats = lambda ct: per_type[ct]
    out = api.get_charge_monthly_stats_all()
    assert out.get("code") == 0, out
    rows = out.get("data") or []
    assert len(rows) == 1
    assert rows[0]["chargingTimes"] == 5
    assert rows[0]["chargingCapacity"] == pytest.approx(50.5)


@pytest.mark.parametrize("form", [0, 0.0, "0", "0.0"])
def test_charge_total_kwh_string_zero(form):
    per_type = {ct: {"code": form, "data": [{"year": 2026, "month": 12,
                                            "chargingCapacity": 10.0}]}
                for ct, _p in CHARGE_TYPES}
    api = _api()
    api.get_charge_monthly_stats = lambda ct: per_type[ct]
    assert api.get_charge_total_kwh() == pytest.approx(
        10.0 * len(CHARGE_TYPES))


@pytest.mark.parametrize("form", [0, 0.0, "0", "0.0"])
def test_travel_current_month_km_string_zero(form):
    api = _api()
    api.get_travel_monthly = lambda y, m: {
        "code": form,
        "data": {"travelMileage": 120.4, "elecMileage": 100.0,
                 "hybridMileage": 20.4, "avgElecEnergy": 15.0, "dailyList": [{}]}}
    out = api.get_travel_current_month_km()
    assert isinstance(out, dict), out
    assert out["km"] == pytest.approx(120.4)
    assert out["elec_km"] == pytest.approx(100.0)
    assert out["days"] == 1


@pytest.mark.parametrize("form", [0, 0.0, "0", "0.0"])
def test_task_dict_string_zero(form):
    api = _api()
    api._task_call = lambda method, path: {
        "code": form, "data": {"conditions": [], "actions": []}}
    out = api.get_task_dict()
    assert isinstance(out, dict) and out.get("code") == form


@pytest.mark.parametrize("code", [100105, "100105", "N/A"])
def test_travel_current_month_km_failure_is_none(code):
    api = _api()
    api.get_travel_monthly = lambda y, m: {"code": code, "data": {}}
    assert api.get_travel_current_month_km() is None


def test_task_dict_missing_code_is_none():
    api = _api()
    api._task_call = lambda method, path: {"data": {"conditions": []}}
    assert api.get_task_dict() is None


# ------------------------------------------------------- 不再出现第四种写法
BAD_COMPARE = ("code == 0", "code != 0", "code == 100105",
               "code not in (None, 0)", 'code in (0, "0")', "code not in (0, None)")


@pytest.mark.parametrize("path", [LI_API_SRC, INIT_SRC], ids=["li_api", "__init__"])
def test_no_raw_code_comparison(path):
    """AST 口径：任何 `...["code"]` / `....get("code")` 都不得与字面码直接比较。"""
    src = _strip_docstrings(path.read_text(encoding="utf-8"))
    offenders = []
    for node in ast.walk(ast.parse(src)):
        if not isinstance(node, ast.Compare):
            continue
        text = ast.unparse(node)
        left = ast.unparse(node.left)
        if '"code"' not in left and "'code'" not in left:
            continue
        for part in [left] + [ast.unparse(c) for c in node.comparators]:
            if part in {"0", "100105", '"0"', "'0'"} \
                    or part.startswith(("(None", "(0", "(0,")):
                offenders.append(text)
                break
    assert not offenders, offenders


@pytest.mark.parametrize("path", [LI_API_SRC, INIT_SRC], ids=["li_api", "__init__"])
def test_no_legacy_literal_compare_leftovers(path):
    """文本兜底：旧三写法不得以任何缩进残留。"""
    src = _strip_docstrings(path.read_text(encoding="utf-8"))
    for bad in BAD_COMPARE:
        assert bad not in src, bad


def test_helpers_are_single_source():
    """成功码集合只有一个来源；两处判定都必须过助手，不许再写 `in (...)`。"""
    src = LI_API_SRC.read_text(encoding="utf-8")
    assert 'HTTP_OK_CODES: tuple[str, ...] = ("0",)' in src
    ns: dict = {}
    tree = ast.parse(src)
    names = {n.name for n in tree.body if isinstance(n, ast.FunctionDef)}
    assert {"response_code_ok", "is_response_code"} <= names
    ns = {n.name: n for n in tree.body if isinstance(n, ast.FunctionDef)}
    assert ns["response_code_ok"].body  # 不是空壳


def test_init_handlers_all_use_helper():
    """__init__ 四个服务 handler 的 code 判定必须都调 response_code_ok。"""
    src = INIT_SRC.read_text(encoding="utf-8")
    # 模块级只导入一次（不再每个 handler 各写一行局部 import）
    assert src.count("from .li_api import response_code_ok") == 1
    assert src.count("response_code_ok(code)") == 4
