"""冰箱能力判定读 Hpcm 的数值形态口径（自检第 40 轮）.

`fridge_capability()`（climate 平台 setup 时决定要不要建「冰箱」实体、以及
走 V1 还是 V2 策略）有两处拿 Hpcm 的**原始值**做字符串比较：

  · `supported = str(configured) == "1"`，`configured = hpcm.get("hc_car_refrigeratory")`
  · `platform = api._hmi_platform() or str(hpcm.get("hmi_platform") or "")`

Hpcm 是 `json.loads` 之后的 dict，同一份 JSON 里 `"1"` 与 `1`、`1.0` 都会
出现（`_platform_from_vss` 早在 2026-12-23 就为 `"6.0"` 加过容错，第 39 轮
已把它收成 `flag_values.normalize_code` 唯一实现）。于是：

  · 有冰箱的车（`hc_car_refrigeratory` = `1.0` / `"1.0"`）→ `"1.0" != "1"`
    ⇒ 判「没有冰箱」⇒ **冰箱实体整个不建**（用户 L8 真有冰箱，实体消失）；
  · 8797 车（`hmi_platform` = `1.0`）在 VSS 缓存还没到位时取 Hpcm 兜底
    ⇒ `"1.0" != "1"` ⇒ 归到 V1 策略（温度区间 0..7 且读侧减 1）而非 V2。

下面既锁行为（各形态必须给出与 `"1"` 相同/相同的结论），也锁「别再写裸比较」
（`fridge_capability` 体内不得再对这两个值用 `str(...) == "1"`）。
"""

from __future__ import annotations

import ast
from pathlib import Path
from types import SimpleNamespace

import pytest

from .test_fridge_control import fridge  # noqa: F401  （复用 HA 桩 fixture）
from .test_hmi_platform_mesh import _api, li_api


def _coord(hpcm: dict) -> SimpleNamespace:
    """只带 Hpcm 的 coordinator（不走 config_code 兜底分支）。"""
    return SimpleNamespace(data={"vss": {"hu_diag": {"value": dict(hpcm)}}})


# ---------------------------------------------------------------- 硬件标志形态

@pytest.mark.parametrize("configured", [
    "1",          # 基线：字符串整数
    1,            # JSON 数字（int）
    1.0,          # JSON 数字（float）★ 旧实现落空
    "1.0",        # 字符串小数形态 ★ 旧实现落空
    " 1 ",        # 带空白
])
def test_hardware_flag_float_forms_mean_supported(fridge, li_api, configured):
    """`hc_car_refrigeratory` 的整数/小数形态都应判「有冰箱」。"""
    api = _api(li_api, "1", True)
    cap = fridge.fridge_capability(_coord({"hc_car_refrigeratory": configured,
                                           "hmi_platform": "1"}), api)
    assert cap == 2


@pytest.mark.parametrize("configured", [
    "0", 0, 0.0, "0.0", "2", 2, 2.0, "2.0", "", "N/A", True, False,
])
def test_hardware_flag_non_one_stays_unsupported(fridge, li_api, configured):
    """只有精确的 1 才算「有冰箱」—— 其余形态的旧结论必须保持不变。"""
    api = _api(li_api, "1", True)
    assert fridge.fridge_capability(
        _coord({"hc_car_refrigeratory": configured, "hmi_platform": "1"}), api) == 0


def test_hardware_flag_true_is_not_one(fridge, li_api):
    """`True` 不是「1」：旧实现 `str(True)`="True" 判否，这里不许翻成有冰箱."""
    api = _api(li_api, "1", True)
    assert fridge.fridge_capability(
        _coord({"hc_car_refrigeratory": True, "hmi_platform": "1"}), api) == 0


# ------------------------------------------------------------ 平台代号兜底形态

@pytest.mark.parametrize(("hpcm_platform", "expected"), [
    ("1", 2),      # 基线
    (1, 2),        # JSON 数字 int
    (1.0, 2),      # JSON 数字 float ★ 旧实现落空 → 误判 V1
    ("1.0", 2),    # 字符串小数形态 ★ 旧实现落空 → 误判 V1
    (" 1 ", 2),    # 带空白（旧实现 `str(" 1 ")` 也落空）
])
def test_platform_fallback_float_forms(fridge, li_api, hpcm_platform, expected):
    """VSS 缓存未到位（`_hmi_platform()` 为空）时用 Hpcm 兜底，形态也要归一。"""
    api = _api(li_api, None, True)          # 没有 VSS Hpcm → _hmi_platform() == ""
    assert api._hmi_platform() == ""
    cap = fridge.fridge_capability(
        _coord({"hc_car_refrigeratory": "1", "hmi_platform": hpcm_platform}), api)
    assert cap == expected


@pytest.mark.parametrize("hpcm_platform", ["6", 6, 6.0, "6.0"])
def test_platform_fallback_non_8797_is_v1(fridge, li_api, hpcm_platform):
    api = _api(li_api, None, True)
    cap = fridge.fridge_capability(
        _coord({"hc_car_refrigeratory": "1", "hmi_platform": hpcm_platform}), api)
    assert cap == 1


@pytest.mark.parametrize("hpcm_platform", [None, "", "  ", "N/A", 0, "0", 0.0, "0.0"])
def test_platform_missing_stays_zero(fridge, li_api, hpcm_platform):
    """平台取不到 / 代号 0（未配置）时能力 0：不建冰箱实体.

    `normalize_code` 把所有形态的「未知」都收成同一条路：认不出的 → ""，
    `0` 视同未配置（`VehicleHpcm.hmi_platform` 的 `or "0"` 兜底就是这个含义，
    真实代号只见过 1..6）。旧实现里 `"N/A"`→V1、数字 `0` 被 `or ""` 吞成 0，
    同一件事两个答案；现在统一。
    """
    api = _api(li_api, None, True)
    hpcm = {"hc_car_refrigeratory": "1"}
    if hpcm_platform is not None:
        hpcm["hmi_platform"] = hpcm_platform
    assert fridge.fridge_capability(_coord(hpcm), api) == 0


def test_vss_platform_wins_over_hpcm(fridge, li_api):
    """VSS 上已有平台代号时以它为准（Hpcm 里的形态不参与）。"""
    api = _api(li_api, "1", True)
    assert fridge.fridge_capability(
        _coord({"hc_car_refrigeratory": "1", "hmi_platform": "6.0"}), api) == 2


# ------------------------------------------------------------- config_code 兜底

@pytest.mark.parametrize(("value", "expected"), [
    ('{"vehRefrigerator":"LI1"}', 2),
    ({"vehRefrigerator": "LI1"}, 2),  # 已解析的 dict 形态
    ('{"vehRefrigerator":"LI2"}', 0),
    ('{"vehRefrigerator":1.0}', 0),   # 非品牌串
    ("not-json", 0),
    (None, 0),
])
def test_config_code_fallback_unchanged(fridge, li_api, value, expected):
    """Hpcm 没有该字段时走 config_code（`vehRefrigerator == "LI1"`）—— 结论不变."""
    api = _api(li_api, "1", True)
    coord = SimpleNamespace(data={"vss": {"config_code": {"value": value}}})
    assert fridge.fridge_capability(coord, api) == expected


# ----------------------------------------------------------------- 源码守卫

_FRIDGE = Path(__file__).resolve().parents[1] / "custom_components" / "lixiang_auto" / "fridge.py"


def _capability_body() -> str:
    tree = ast.parse(_FRIDGE.read_text(encoding="utf-8"))
    for node in tree.body:
        if isinstance(node, ast.FunctionDef) and node.name == "fridge_capability":
            body = node.body
            if (body and isinstance(body[0], ast.Expr)
                    and isinstance(body[0].value, ast.Constant)
                    and isinstance(body[0].value.value, str)):
                body = body[1:]          # 去掉 docstring
            return "\n".join(ast.unparse(stmt) for stmt in body)
    raise AssertionError("fridge.py 里找不到 fridge_capability")


def test_capability_uses_normalizer():
    body = _capability_body()
    assert "normalize_code(" in body, body
    # 不许再出现「裸 str 比较」
    assert "str(configured)" not in body, body
    assert 'str(hpcm.get("hmi_platform")' not in body, body


def test_flag_values_exposes_single_normalizer():
    """归一函数仍只有一处实现（`flag_values.normalize_code`）."""
    import flag_values
    assert callable(flag_values.normalize_code)
    src = Path(flag_values.__file__).read_text(encoding="utf-8")
    tree = ast.parse(src)
    defs = [n.name for n in ast.walk(tree)
            if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef))]
    assert defs.count("normalize_code") == 1
