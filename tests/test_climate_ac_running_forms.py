"""空调运行状态（`ac_on` / 风速）的读法 —— 自检第 55 轮。

★ 缺陷（本测试锁定）：`LiCarClimate._ac_running` 的兜底分支原来是

    str(val).strip().upper() not in ("0", "OFF", "FALSE")

—— **非空即真**。`""`（信号在但值为空）、`"N/A"`、`"--"`、`"unknown"` 全部被读成
「空调在运行」。这类占位串在服务端确有先例（第 40 轮冰箱能力就撞过 `"N/A"` →
被当作「有冰箱」）。后果：

  ① 空调在**没有任何可信信号**时 `hvac_mode` 显示「制冷/制热」；
  ② `async_set_temperature` 里 `running is False` 才短路「只记温度不下发」，
     被误读成「在运行」时会**真的下发开机命令** —— 用户只想调温度，车里的空调
     却被这一条打开。

数字路径的 `int(float(val)) == 1` 也把 `2` 直接判成「停止」（同样是猜），
风速兜底还多一个 `"CLOSED"/"NONE"` 白名单却漏了 `"N/A"`。

修法：抽 `_ac_on_state()`（1=运行 / 0=停止 / 其它与认不出的 → None）与
`_fan_speed_running()`（>0=运行 / 0=停止 / 认不出 → None），都走
`flag_values.coerce_flag_number`；`_ac_running` 在读不出 `ac_on` 时改看风速，
与「无信号」同口径。
"""
from __future__ import annotations

import ast
import asyncio
import copy
from pathlib import Path

import pytest

from .test_climate_optimistic_ttl import (
    ATTR_TEMPERATURE,
    FakeClimate,
    _HVAC_NS,
    _HVACMode,
    _vss,
)

INTEG = Path(__file__).resolve().parent.parent / "custom_components" / "lixiang_auto"
TREE = ast.parse((INTEG / "climate.py").read_text(encoding="utf-8"))

_ac_on_state = _HVAC_NS["_ac_on_state"]
_fan_speed_running = _HVAC_NS["_fan_speed_running"]


def _run(coro):
    return asyncio.run(coro)


# ---------- ① `_ac_on_state` 形态矩阵 ----------

@pytest.mark.parametrize(("raw", "expect"), [
    # 开关语义：只有 1 算运行
    ("1", True),
    ("1.0", True),
    (1, True),
    (1.0, True),
    (" 1 ", True),
    ("ON", True),
    ("true", True),
    ("True", True),
    ("0", False),
    ("0.0", False),
    (0, False),
    (0.0, False),
    (" 0 ", False),
    ("OFF", False),
    ("false", False),
    ("closed", False),
    # 认不出 / 不可信 → None（不猜）
    (None, None),
    ("", None),
    ("   ", None),
    ("N/A", None),
    ("--", None),
    ("unknown", None),
    ("中文", None),
    ("2", None),          # 旧实现判成「停止」，同样是猜
    (2, None),
    ("3", None),
    (float("nan"), None),
    (float("inf"), None),
    (True, True),         # 布尔 True 是 1 → 运行
    (False, False),
])
def test_ac_on_state_matrix(raw, expect):
    got = _ac_on_state(raw)
    assert got is expect or got == expect, f"{raw!r} → {got!r}，期望 {expect!r}"


@pytest.mark.parametrize(("raw", "expect"), [
    ("0", False),
    ("0.0", False),
    (0, False),
    ("1", True),
    ("2", True),          # 风速是档位：非零即运行
    ("3", True),
    (3, True),
    ("ON", True),
    ("off", False),
    (None, None),
    ("", None),
    ("N/A", None),
    ("--", None),
    (float("nan"), None),
])
def test_fan_speed_running_matrix(raw, expect):
    got = _fan_speed_running(raw)
    assert got is expect or got == expect, f"{raw!r} → {got!r}，期望 {expect!r}"


# ---------- ② `_ac_running`：认不出时不再「非空即真」 ----------

@pytest.mark.parametrize("bad_on", ["N/A", "--", "unknown", "中文", ""])
def test_unknown_ac_on_without_fan_is_unknown(bad_on):
    """没有任何可信信号 → unknown（旧实现返回 True = 「在运行」）。"""
    assert FakeClimate(_vss(on=bad_on))._ac_running() is None


@pytest.mark.parametrize("bad_on", ["N/A", "", "unknown"])
def test_unknown_ac_on_falls_back_to_fan_off(bad_on):
    """`ac_on` 认不出 → 看风速；风速 0 → 停止（旧实现恒 True）。"""
    assert FakeClimate(_vss(on=bad_on, fan="0"))._ac_running() is False


@pytest.mark.parametrize("bad_on", ["N/A", "", "unknown"])
def test_unknown_ac_on_falls_back_to_fan_on(bad_on):
    assert FakeClimate(_vss(on=bad_on, fan="3"))._ac_running() is True


@pytest.mark.parametrize(("raw", "expect"), [
    ("1", True),
    ("1.0", True),
    ("ON", True),
    ("0", False),
    ("0.0", False),
    ("OFF", False),
])
def test_known_ac_on_paths_unchanged(raw, expect):
    """已知形态仍按原判据（第 37 轮口径不变）。"""
    assert FakeClimate(_vss(on=raw))._ac_running() is expect


def test_ac_on_two_is_unknown_and_uses_fan():
    """`2` 旧实现判「停止」；现在按未知处理 → 交给风速。"""
    assert FakeClimate(_vss(on="2", fan="2"))._ac_running() is True


@pytest.mark.parametrize("bad_fan", ["N/A", "--", "", "unknown"])
def test_fan_speed_unknown_is_unknown(bad_fan):
    """风速兜底同样不能「非空即真」（旧实现的 `"N/A"` 漏网）。"""
    assert FakeClimate(_vss(on="0", fan=bad_fan))._ac_running() is False
    assert FakeClimate(_vss(fan=bad_fan))._ac_running() is None


def test_missing_signals_both_absent():
    assert FakeClimate({})._ac_running() is None


# ---------- ③ 对 hvac_mode / 调温的连带影响 ----------

@pytest.mark.parametrize("bad_on", ["N/A", "", "unknown"])
def test_hvac_mode_unknown_is_not_heating(bad_on):
    """空调其实关着（风速 0）时不能再显示「制冷/制热」。"""
    ent = FakeClimate(_vss(on=bad_on, fan="0", inside=30, target=24))
    assert ent.hvac_mode == _HVACMode.OFF


def test_hvac_mode_word_on_still_running():
    """已知词形态不退化。"""
    assert FakeClimate(_vss(on="ON"), ).hvac_mode != _HVACMode.OFF


@pytest.mark.parametrize("bad_on", ["N/A", "", "unknown"])
def test_set_temperature_does_not_power_on_ac_when_off(bad_on):
    """★ 用户场景：空调关着、信号是占位串 → 只调温度**不能**真下发开机。"""
    ent = FakeClimate(_vss(on=bad_on, fan="0", inside=30, target=24))
    _run(ent.async_set_temperature(**{ATTR_TEMPERATURE: 24}))
    assert not ent.sent, "空调其实关着时调温把车里的空调打开了"
    assert ent._optimistic_temp == 24.0


def test_set_temperature_still_sends_when_ac_on():
    """空调确实在运行（风速 3）时仍要真下发。"""
    ent = FakeClimate(_vss(on="N/A", fan="3", inside=30, target=24))
    _run(ent.async_set_temperature(**{ATTR_TEMPERATURE: 24}))
    assert ent.sent, "空调在跑却不发命令"


def test_set_temperature_unknown_state_still_sends():
    """全未知时按原设计「不短路」下发（`running is False` 才算关着）。"""
    ent = FakeClimate({})
    _run(ent.async_set_temperature(**{ATTR_TEMPERATURE: 24}))
    assert ent.sent


# ---------- ④ 源码守卫 ----------

def _class(name: str) -> ast.ClassDef:
    for node in TREE.body:
        if isinstance(node, ast.ClassDef) and node.name == name:
            return node
    raise AssertionError(f"climate.py 里没有 class {name}")


def _method(cls_name: str, name: str) -> ast.FunctionDef:
    for node in ast.walk(_class(cls_name)):
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) and node.name == name:
            return node
    raise AssertionError(f"{cls_name} 里没有 {name}")


def _no_doc(node: ast.AST) -> str:
    """剥 docstring 再 unparse —— 说明文字里提到旧写法不算「代码还在用」。"""
    node = copy.deepcopy(node)
    body = list(getattr(node, "body", []))
    if (body and isinstance(body[0], ast.Expr)
            and isinstance(body[0].value, ast.Constant)
            and isinstance(body[0].value.value, str)):
        node.body = body[1:] or [ast.Pass()]
    return ast.unparse(node)


def test_ac_running_uses_helpers_and_drops_whitelist():
    """`_ac_running` 必须走两个助手，旧的白名单兜底不得回潮。"""
    src = _no_doc(_method("LiCarClimate", "_ac_running"))
    assert "_ac_on_state" in src
    assert "_fan_speed_running" in src
    assert 'not in ("0"' not in src, "「非空即真」白名单回潮"
    assert "int(float(" not in src, "又在方法里就地解析，应走 helper"


def test_helpers_are_module_level_and_use_coerce():
    for name in ("_ac_on_state", "_fan_speed_running"):
        nodes = [n for n in TREE.body
                 if isinstance(n, ast.FunctionDef) and n.name == name]
        assert len(nodes) == 1, f"{name} 必须恰好一个模块级实现"
        src = _no_doc(nodes[0])
        assert "coerce_flag_number" in src, f"{name} 未走统一归一"
        assert "not in (" not in src, f"{name} 里还有白名单兜底"


def test_climate_imports_coerce_from_flag_values():
    src = (INTEG / "climate.py").read_text(encoding="utf-8")
    assert "from .flag_values import" in src
    assert "coerce_flag_number" in src.split("from .flag_values import", 1)[1][:200]
