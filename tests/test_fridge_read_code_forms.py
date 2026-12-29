"""冰箱读侧数值代号的形态口径（自检第 47 轮）.

`FridgeClimate._read` 原先裸 `int(signal.get("value"))`。VSS 的值一律以
**字符串**回来，且偶发小数形态（第 39 轮在 Hpcm 的 `hmi_platform`、第 45 轮在
`MainDoor` / `sentinelStatus` / `sentinelSwitch` 都已实证 `"1.0"` / `"0.0"`），
`int("0.0")` 直接 ValueError → 被 `except` 吞成 None：

  · `fridge_status` = `"0.0"` → `_power()` None ⇒ `hvac_mode` / `preset_mode` /
    目标温度全成 unknown（用户 L8 有真冰箱，卡片整块变灰，而车里冰箱在制冷）；
  · `fridge_mode` = `"1.0"` → 工作模式 / 制冷制热分不清；
  · `fridge_cool_temp` = `"4294967290.0"`（V2 用无符号编码负数）→ 温度读不到。

下面既锁各形态的结论，也锁「`_read` 里不再出现裸 `int(...)`」。空串必须
返回 None（`coerce_flag_number("")` 会走 `_FALSE_WORDS` 返回 0，那是「标志位关」
的语义，不能拿来表示「信号没上报」）。
"""

from __future__ import annotations

import ast
import re
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from .test_fridge_control import fridge  # noqa: F401  （复用 HA 桩 fixture）
from .test_hmi_platform_mesh import _api, li_api


def _entity(fridge, li_api, vss: dict, *, capability: int = 1):
    """V1 策略的冰箱实体（用户 L8 属此类，`_is_v2=False`，温度 0..7）。"""
    api = _api(li_api, "1", True)
    coordinator = SimpleNamespace(
        async_request_refresh=AsyncMock(),
        data={"vss": dict(vss)},
    )
    return fridge.FridgeClimate(coordinator, api, None, "TESTVIN",
                                capability=capability)


# ---------------------------------------------------------------- _read 形态

@pytest.mark.parametrize("value,expected", [
    ("1", 1),            # 基线：字符串整数
    (" 1 ", 1),          # 带空白
    ("1.0", 1),          # 字符串小数形态 ★ 旧实现 ValueError → None
    ("0.0", 0),          # ★ 旧实现 ValueError → None（冰箱被显示成 unknown）
    ("-1", -1),          # 负数代号（温度侧会用）
    (1, 1),              # JSON 数字 int
    (1.0, 1),            # JSON 数字 float
    (0, 0),
    (0.0, 0),
    ("4294967290", 4294967290),      # V2 无符号编码的负数
    ("4294967290.0", 4294967290),    # ★ 同上 + 小数形态
    ("  6  ", 6),
])
def test_read_accepts_code_forms(fridge, li_api, value, expected):
    entity = _entity(fridge, li_api, {"fridge_status": {"value": value}})
    assert entity._read("fridge_status") == expected


@pytest.mark.parametrize("value", [
    None, "", "   ", "N/A", "--", "nan", "inf", "制冷", [1], {"a": 1},
])
def test_read_unparsable_is_unknown(fridge, li_api, value):
    """认不出的形态一律 None —— 不猜 0（0 在状态码里是「关」）。"""
    entity = _entity(fridge, li_api, {"fridge_status": {"value": value}})
    assert entity._read("fridge_status") is None


def test_read_missing_signal_is_unknown(fridge, li_api):
    entity = _entity(fridge, li_api, {})
    assert entity._read("fridge_status") is None
    assert entity._read("fridge_mode") is None


# ------------------------------------------------------------- 上层属性结论

@pytest.mark.parametrize("status", ["0", "0.0", 0, 0.0, " 0 "])
def test_power_off_forms(fridge, li_api, status):
    """状态码 0/4/5 = 关机；小数形态也必须认出。"""
    entity = _entity(fridge, li_api, {"fridge_status": {"value": status}})
    assert entity.hvac_mode == "off"


@pytest.mark.parametrize("status,mode,expected", [
    ("3", "1", "制冷"),          # 基线
    ("3.0", "1.0", "制冷"),      # ★ 两处都是小数形态
    ("3.0", "2.0", "制热"),
    ("3.0", "0.0", None),        # 模式码 0 = 无模式（旧实现同结论）
])
def test_mode_forms(fridge, li_api, status, mode, expected):
    entity = _entity(fridge, li_api, {
        "fridge_status": {"value": status},
        "fridge_mode": {"value": mode},
    })
    assert entity._mode() == expected


def test_target_temperature_survives_code_forms(fridge, li_api):
    """目标温度读到的值必须与旧实现的整数形态一致（V1 减 1 并 clamp 0..7）。"""
    entity = _entity(fridge, li_api, {
        "fridge_status": {"value": "3.0"},
        "fridge_mode": {"value": "1.0"},
        "fridge_cool_temp": {"value": "1.0"},
    })
    assert entity.target_temperature == 0        # 1 - 1 = 0（clamp 下界）


def test_unsigned_negative_cool_temp_wrap(fridge, li_api):
    """V2 无符号编码：4294967290 = -6，小数形态也要能换回负数。"""
    entity = _entity(fridge, li_api, {
        "fridge_status": {"value": "3.0"},
        "fridge_mode": {"value": "1.0"},
        "fridge_cool_temp": {"value": "4294967290.0"},
    }, capability=2)
    assert entity._temperature("cool") == -6


def test_heat_temperature_offset_with_code_form(fridge, li_api):
    """独立制热显示：raw 6..21 时 +29（`"6.0"` 也要认）。"""
    entity = _entity(fridge, li_api, {
        "fridge_status": {"value": "3.0"},
        "fridge_mode": {"value": "2.0"},
        "fridge_heat_temp": {"value": "6.0"},
    })
    assert entity._temperature("heat") == 35


def test_extra_attributes_are_real_values(fridge, li_api):
    """整页属性：全是小数形态时也必须给出真值，而不是一片 None。"""
    entity = _entity(fridge, li_api, {
        "fridge_status": {"value": "3.0"},
        "fridge_mode": {"value": "2.0"},
        "fridge_cool_temp": {"value": "1.0"},
        "fridge_heat_temp": {"value": "10.0"},
    })
    assert entity.extra_state_attributes == {
        "工作模式": "制热",
        "制冷目标温度": 0,
        "制热目标温度": 39,
    }


# ----------------------------------------------------------------- 源码守卫

_FRIDGE = Path(__file__).resolve().parents[1] / "custom_components" / "lixiang_auto" / "fridge.py"


def _body(name: str) -> str:
    tree = ast.parse(_FRIDGE.read_text(encoding="utf-8"))
    for node in ast.walk(tree):
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) and node.name == name:
            body = node.body
            if (body and isinstance(body[0], ast.Expr)
                    and isinstance(body[0].value, ast.Constant)
                    and isinstance(body[0].value.value, str)):
                body = body[1:]          # 去掉 docstring
            return "\n".join(ast.unparse(stmt) for stmt in body)
    raise AssertionError(f"fridge.py 里找不到 {name}")


def test_read_uses_code_int():
    body = _body("_read")
    assert "_code_int(" in body, body
    # 裸 `int(signal.get(...))` 不许再回来（`_code_int(` 里也有 "int("，用词边界区分）
    assert not re.search(r"\bint\(\s*signal\s*\.", body), body


def test_code_int_guards_empty_string():
    """空串必须先挡掉，不能落到 `coerce_flag_number("")` 的 0。"""
    src = _FRIDGE.read_text(encoding="utf-8")
    tree = ast.parse(src)
    names = [n.name for n in ast.walk(tree) if isinstance(n, ast.FunctionDef)]
    assert names.count("_code_int") == 1
    body = _body("_code_int")
    assert "strip()" in body, body
