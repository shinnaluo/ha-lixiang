"""读侧数值码不再裸 `int()`（自检第 45 轮）。

三处读服务端「0/1 代号」仍用裸 `int()`，而同一份 JSON 里 `.0` 形态已多次实证
（第 39/40/42/44 轮各自踩过）：

  · `lock.py` `is_locked`：`int(sig["value"]) == 0` → `"0.0"` ValueError →
    门锁实体显示 unknown（其实是「已落锁」）
  · `binary_sensor.py` JSON_FIELD：`int(obj.get(field, 0)) != 0` →
    哨兵 `{"sentinelStatus": "0.0"}` → unknown（而不是「关」）
  · `switch.py` `__SENTRY__`：`bool(int(o.get("sentinelSwitch", 0)))` →
    `"1.0"` ValueError 被吞成 None → 哨兵开关显示 unknown（明明开着）

本文件锁死改后口径（统一走 `flag_values.coerce_flag_number`）：
数字 / 数字串 / `.0` / 两侧空格 / 真值词 → 正常判定；
bool 沿用旧口径；认不出的 → None（不猜）。
"""

import ast
import json
import re
from pathlib import Path

from flag_values import coerce_flag_number

PKG = Path(__file__).resolve().parents[1] / "custom_components" / "lixiang_auto"
LOCK = PKG / "lock.py"
BINARY = PKG / "binary_sensor.py"
SWITCH = PKG / "switch.py"


def _load_helper(path: Path, name: str, extra: dict | None = None,
                 legacy=None) -> object:
    """从真实模块里切出纯助手；回退反证时助手不存在 → 用「旧实现等价物」垫上.

    ★ 若不做这个回落，回退源码时会在**收集阶段**抛 AssertionError，
      整模块 error 就数不出 failed 了（第 38/39/41/42/43 轮的同一个坑）。
    """
    tree = ast.parse(path.read_text(encoding="utf-8"))
    fn = [n for n in tree.body
          if isinstance(n, ast.FunctionDef) and n.name == name]
    ns = {"coerce_flag_number": coerce_flag_number}
    ns.update(extra or {})
    if fn:
        exec(compile(ast.Module(body=fn, type_ignores=[]), f"<{name}>", "exec"), ns)
        return ns[name]
    assert legacy is not None, f"{path.name} 里找不到 {name}"
    return legacy


def _legacy_locked(value):
    """旧写法：`int(sig["value"]) == 0`（无 try 之外的归一）。"""
    try:
        return int(value) == 0
    except (TypeError, ValueError):
        return None


def _legacy_json_field_on(value, field):
    """旧写法：`int(obj.get(field, 0)) != 0`。"""
    try:
        obj = json.loads(value) if isinstance(value, str) else value
        return int(obj.get(field, 0)) != 0
    except (TypeError, ValueError, AttributeError):
        return None


def _legacy_sentry_on(value):
    """旧写法：`bool(int(o.get("sentinelSwitch", 0)))`。"""
    try:
        obj = json.loads(value) if isinstance(value, str) else value
        return bool(int(obj.get("sentinelSwitch", 0)))
    except (TypeError, ValueError, AttributeError):
        return None


locked_from_value = _load_helper(LOCK, "_locked_from_value", legacy=_legacy_locked)
json_field_on = _load_helper(BINARY, "_json_field_on",
                             extra={"json": json}, legacy=_legacy_json_field_on)
sentry_on = _load_helper(SWITCH, "_sentry_on", legacy=_legacy_sentry_on)


# ---------------------------------------------------------------- 门锁

LOCKED_FORMS = [0, 0.0, "0", "0.0", " 0 ", "0.00"]
UNLOCKED_FORMS = [1, 1.0, "1", "1.0", " 1 ", 2, 2.0, "2", "2.0"]


def test_lock_locked_forms():
    for val in LOCKED_FORMS:
        assert locked_from_value(val) is True, val


def test_lock_unlocked_forms():
    for val in UNLOCKED_FORMS:
        assert locked_from_value(val) is False, val


def test_lock_unknown_forms():
    for val in (None, "N/A", "", " ", "--", [0], {"0": 1}, float("nan")):
        assert locked_from_value(val) is None, val


def test_lock_false_word_means_locked():
    """`false` → 0 → 已落锁（与服务端数值口径一致，不是「非空即真」）。"""
    assert locked_from_value("false") is True
    assert locked_from_value("true") is False


# ---------------------------------------------------------------- 哨兵 JSON 字段

def _status(v):
    return json.dumps({"sentinelStatus": v})


import json  # noqa: E402  (放在 import 段之后会打乱上面的 helper 构造)


def test_json_field_on_forms():
    cases = [
        (_status(1), True),
        (_status(0), False),
        (_status("1"), True),
        (_status("0"), False),
        (_status("1.0"), True),
        (_status("0.0"), False),
        (_status(1.0), True),
        (_status(0.0), False),
        (_status(" 0.0 "), False),
        (_status(2), True),
        (_status("true"), True),
        (_status("false"), False),
        (_status(True), True),
        (_status(False), False),
    ]
    for raw, expect in cases:
        assert json_field_on(raw, "sentinelStatus") is expect, raw

    # 传 dict 也要认（上游有时已解析）
    assert json_field_on({"sentinelStatus": "1.0"}, "sentinelStatus") is True
    assert json_field_on({"sentinelStatus": "0.0"}, "sentinelStatus") is False


def test_json_field_missing_defaults_to_off():
    """字段缺失沿用旧口径：按 0 处理（=关），不是 unknown。"""
    assert json_field_on('{"other": 1}', "sentinelStatus") is False
    assert json_field_on({}, "sentinelStatus") is False


def test_json_field_unknown_forms():
    for raw in (None, "", "N/A", "{bad json", '{"sentinelStatus": "N/A"}',
                [1, 2], 5, '"just a string"'):
        assert json_field_on(raw, "sentinelStatus") is None, raw


# ---------------------------------------------------------------- 哨兵开关（switch）

def _sw(v):
    return json.dumps({"sentinelSwitch": v})


def test_sentry_switch_forms():
    cases = [
        (_sw(1), True),
        (_sw(0), False),
        (_sw("1.0"), True),
        (_sw("0.0"), False),
        (_sw(1.0), True),
        (_sw(0.0), False),
        (_sw(" 1 "), True),
        (_sw("true"), True),
        (_sw("false"), False),
        (_sw(2), True),
    ]
    for raw, expect in cases:
        assert sentry_on(raw) is expect, raw
    assert sentry_on({"sentinelSwitch": "1.0"}) is True
    assert sentry_on({"sentinelSwitch": "0.0"}) is False
    assert sentry_on({}) is False          # 字段缺失沿用旧口径（=关）


def test_sentry_switch_unknown_forms():
    for raw in (None, "", "N/A", "{bad", [1], 5):
        assert sentry_on(raw) is None, raw


# ---------------------------------------------------------------- 源码守卫

def _strip_docstrings(node: ast.AST) -> None:
    """去掉模块/类/函数的第一条 docstring.（docstring 里会引用旧写法）"""
    for child in ast.walk(node):
        if not isinstance(
            child,
            (ast.Module, ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef),
        ):
            continue
        body = child.body
        if body and isinstance(body[0], ast.Expr) \
                and isinstance(body[0].value, ast.Constant) \
                and isinstance(body[0].value.value, str):
            child.body = body[1:] or [ast.Pass()]


def _code_source(path: Path) -> str:
    """剥掉 docstring 后的源码（ast.unparse：注释也没了，引号变单引号）。"""
    tree = ast.parse(path.read_text(encoding="utf-8"))
    _strip_docstrings(tree)
    return ast.unparse(tree)


def test_lock_property_uses_helper():
    tree = ast.parse(LOCK.read_text(encoding="utf-8"))
    cls = [n for n in tree.body
           if isinstance(n, ast.ClassDef) and n.name == "LiCarDoorLock"]
    assert cls, "LiCarDoorLock 不见了"
    props = [n for n in cls[0].body
             if isinstance(n, ast.FunctionDef) and n.name == "is_locked"]
    assert props, "is_locked 不见了"
    body = ast.unparse(props[0])
    assert "_locked_from_value(" in body
    assert "int(" not in body


def test_no_bare_int_on_json_field():
    code = _code_source(BINARY)
    assert "int(obj.get(" not in code
    assert "_json_field_on(val, field)" in code


def test_no_bare_bool_int_in_switch_sentry():
    code = _code_source(SWITCH)
    assert "bool(int(o.get(" not in code
    assert re.search(r"__SENTRY__[\s\S]{0,400}?_sentry_on\(v\)", code), "哨兵开关分支应调 _sentry_on(v)"


def test_helpers_validate_json_type():
    """两个 JSON 助手都要挡住「解析出来不是 dict」的形态（旧版会 AttributeError）。"""
    for path, name in ((BINARY, "_json_field_on"), (SWITCH, "_sentry_on")):
        src = ast.unparse([n for n in ast.parse(path.read_text(encoding="utf-8")).body
                           if isinstance(n, ast.FunctionDef) and n.name == name][0])
        assert "isinstance(obj, dict)" in src, name
