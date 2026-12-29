"""自检第 46 轮：能力表「平台代号」的形态归一（`VehicleAbility.platform`）。

背景：能力表 JSON（assets/{modelId}.json，68 个车型）与 Hpcm 同源，第 39 轮已
实证同一份服务端 JSON 里数值代号会出现 `"1.0"` / 小数 `1.0` 形态。裸
`str(cfg["platform"])` 会把它们变成 `"1.0"` ⇒ `m01_state.is_m_series` 判否
⇒ 通道分流从 real-time-state 掉到 VSS/HTTP，M 系车全部车控失效；features 的
platform 门控也跟着判错（多建恒 unknown 的死实体）。

这里锁三件事：
  1. `VehicleAbility.platform` 对 `1` / `"1"` / `" 1 "` / `1.0` / `"1.0"` 一律给 "1"；
  2. `is_m_series` 对鸭子类型替身（原始形态）也给出同一个答案；
  3. 全部 68 个随包车型配置的 platform 都不会因为归一而变样（回归对照）。
"""
from __future__ import annotations

import ast
import json
import types
from pathlib import Path

import pytest

from flag_values import normalize_code

_INTEG = Path(__file__).resolve().parent.parent / "custom_components" / "lixiang_auto"
_CFG_DIR = _INTEG / "vehicle_configs"


# ----------------------------------------------------------------- 加载真实模块
def _load_module(filename: str, module_name: str) -> types.ModuleType:
    """把整份源码 exec 进一个新模块（相对导入回落成绝对导入）。"""
    src = (_INTEG / filename).read_text(encoding="utf-8")
    if filename == "vehicle_ability.py":
        src = src.replace("from .const import LOGGER_NAME", "LOGGER_NAME = 'test'")
        src = src.replace(
            '_CONFIG_DIR = Path(__file__).parent / "vehicle_configs"',
            f'_CONFIG_DIR = Path({str(_CFG_DIR)!r})')
    mod = types.ModuleType(module_name)
    exec(compile(src, filename, "exec"), mod.__dict__)
    return mod


VA = _load_module("vehicle_ability.py", "va_platform_under_test")
M01 = _load_module("m01_state.py", "m01_platform_under_test")

VehicleAbility = VA.VehicleAbility
is_m_series = M01.is_m_series


def _ability_with(cfg_platform) -> object:
    """造一个只带 `_cfg` 的 VehicleAbility 实例（property 只读 `_cfg`）。"""
    ab = VehicleAbility.__new__(VehicleAbility)
    ab._cfg = {"platform": cfg_platform}
    ab._ability_map = {}
    ab._version_map = {}
    return ab


class _DuckAbility:
    """鸭子类型替身：`platform` 直接吐原始形态（不经 VehicleAbility 归一）。"""

    def __init__(self, plat, unity="M01B"):
        self.platform = plat
        self.unity_model = unity


# ----------------------------------------------------------------- ① platform 形态
@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("1", "1"),
        (1, "1"),
        (1.0, "1"),
        ("1.0", "1"),
        (" 1 ", "1"),
        ("\t1\n", "1"),
        ("2", "2"),
        (2, "2"),
        (2.0, "2"),
        ("2.0", "2"),
        ("", ""),
        ("   ", ""),
        (None, ""),
        (True, ""),
        (False, ""),
        ("N/A", ""),
        ("M01", ""),
        ("-1", ""),
        ("1e0", ""),
        (["1"], ""),
    ],
)
def test_platform_property_forms(raw, expected):
    assert _ability_with(raw).platform == expected


def test_platform_property_never_explodes_on_weird_cfg():
    ab = VehicleAbility.__new__(VehicleAbility)
    ab._cfg = None
    ab._ability_map = {}
    ab._version_map = {}
    assert ab.platform == ""


# ----------------------------------------------------------------- ② is_m_series
@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("1", True),
        (1, True),
        (1.0, True),
        ("1.0", True),
        (" 1 ", True),
        ("2", False),
        (2, False),
        (2.0, False),
        ("2.0", False),
        ("", False),
        (None, False),
        (True, False),
    ],
)
def test_is_m_series_duck_forms(raw, expected):
    # unity_model 给一个 S 系名，避免 M0* 兜底掩盖 platform 判据
    assert is_m_series(_DuckAbility(raw, unity="L6")) is expected


@pytest.mark.parametrize("raw", ["1", 1, 1.0, "1.0", " 1 "])
def test_is_m_series_via_real_ability(raw):
    assert is_m_series(_ability_with(raw)) is True


def test_is_m_series_unity_fallback_still_works():
    """能力表缺失（platform 认不出）时仍按 unityModel M0* 兜底。"""
    assert is_m_series(_DuckAbility("", unity="M01B")) is True
    ab = VehicleAbility.__new__(VehicleAbility)
    ab._cfg = {"unityModel": "M01A"}
    ab._ability_map = {}
    ab._version_map = {}
    assert is_m_series(ab) is True


# ------------------------------------------------------------- ③ 随包配置回归一致
def _all_configs() -> list[tuple[str, dict]]:
    out = []
    for path in sorted(_CFG_DIR.glob("*.json")):
        out.append((path.name, json.loads(path.read_text(encoding="utf-8"))))
    return out


@pytest.mark.parametrize(("fname", "cfg"), _all_configs())
def test_bundled_configs_platform_unchanged(fname, cfg):
    raw = cfg.get("platform", "")
    got = _ability_with(raw).platform
    # 归一后必须等于 normalize_code 的结果，且落在已知代号集合内
    assert got == normalize_code(raw), fname
    assert got in ("", "1", "2"), fname


# ------------------------------------------------------------------- ④ 源码守卫
def _code_source(filename: str) -> str:
    """ast 解析 + 剥 docstring 后 unparse（避免注释/docstring 里的旧写法误命中）。"""
    tree = ast.parse((_INTEG / filename).read_text(encoding="utf-8"))

    class _Strip(ast.NodeTransformer):
        def _drop(self, node):
            body = node.body
            if body and isinstance(body[0], ast.Expr) and \
                    isinstance(body[0].value, ast.Constant) and \
                    isinstance(body[0].value.value, str):
                node.body = body[1:]
            return node

        visit_FunctionDef = _drop
        visit_AsyncFunctionDef = _drop
        visit_ClassDef = _drop

    return ast.unparse(_Strip().visit(tree))


def test_platform_property_uses_normalize_code():
    """`VehicleAbility.platform` 里不许再出现裸 str(cfg["platform"])。"""
    code = _code_source("vehicle_ability.py")
    assert "def platform" in code
    seg = code[code.index("def platform"):]
    seg = seg[:seg.index("def ", 4)] if "def " in seg[4:] else seg
    assert "normalize_code" in seg
    assert "str((self._cfg" not in seg


def test_is_m_series_uses_normalize_code():
    code = _code_source("m01_state.py")
    assert "def is_m_series" in code
    seg = code[code.index("def is_m_series"):]
    assert "normalize_code" in seg
    assert 'str(getattr(ability, "platform"' not in seg
