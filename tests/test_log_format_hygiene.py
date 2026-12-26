"""日志文案卫生检查：占位符不能原样打进日志、参数个数必须与占位符匹配。

★ 背景（2026-12-26 第 7 轮）：li_api.py 的 get_charge_total_kwh 里有三行
  debug 日志残留了字面 ``{d}``：

      _LOGGER.debug("{d}ct=%s code=%s ...", ct, ...)
      _LOGGER.debug("{d}total=%s got=%s", total, got)

  这是早期批量替换（把 ``"debug: {d}"`` 之类的前缀换掉）留下的占位符，
  logging 只做 %-格式化、不会吃 ``{d}``，于是日志里真的打出
  「{d}ct=3 code=0 ...」「{d}total=12.5 got=True」——既污染日志，
  也会被误当成真的格式化参数去排查。

  这类问题自己肉眼扫一遍全仓只找到 3 处，但下次批量替换还会再犯，
  所以落成守卫：扫全仓所有 ``_LOGGER.<level>("<字面量>", ...)``，检查
  ① 字面量里不得出现 ``{name}`` 这种未消耗的格式占位符；
  ② %-占位符个数必须等于传入的实参个数（``exc_info=`` 关键字不算，
     ``*args`` 展开的情况跳过）。
"""

from __future__ import annotations

import ast
import pathlib
import re

IV = pathlib.Path(__file__).resolve().parent.parent / "custom_components"

LOGGER_NAMES = ("_LOGGER", "LOGGER", "LOGGER_")
LEVELS = {"debug", "info", "warning", "error", "exception", "critical"}

# %-格式占位符（排除 %%；含宽度/精度/长度修饰，捕获转换符）
_PCT = re.compile(
    r"%(?!%)[#0\- +]?(?:\d+|\*)?(?:\.(?:\d+|\*))?[hlL]?([diouxXeEfFgGcrsa])")
# 疑似未消耗的 str.format 字段：{d} / {name} / {1}
_BRACE = re.compile(r"\{[A-Za-z_][A-Za-z0-9_]*\}|\{\d+\}")


def _log_calls():
    """产出 (path, lineno, level, msg_str, args_nodes, has_starred, kwargs)。"""
    for f in sorted(IV.rglob("*.py")):
        if "__pycache__" in str(f):
            continue
        tree = ast.parse(f.read_text(encoding="utf-8"))
        for n in ast.walk(tree):
            if not isinstance(n, ast.Call):
                continue
            fn = n.func
            if not (isinstance(fn, ast.Attribute) and fn.attr in LEVELS):
                continue
            if not (isinstance(fn.value, ast.Name) and fn.value.id in LOGGER_NAMES):
                continue
            if not n.args:
                continue
            first = n.args[0]
            if not (isinstance(first, ast.Constant) and isinstance(first.value, str)):
                continue
            rest = n.args[1:]
            yield (f, n.lineno, fn.attr, first.value, rest,
                   any(isinstance(a, ast.Starred) for a in rest), n.keywords)


def test_no_unconsumed_brace_placeholder():
    """日志字面量里不得残留 {d} / {name} 这类占位符。"""
    bad = []
    for f, line, _lv, msg, _rest, _star, _kw in _log_calls():
        for m in _BRACE.finditer(msg):
            bad.append(f"{f.name}:{line} {m.group(0)!r} in {msg[:60]!r}")
    assert not bad, "日志里残留占位符：" + "; ".join(bad)


def test_placeholder_count_matches_args():
    """%-占位符个数必须等于实参个数（否则 logging 会打错/抛格式化异常）。"""
    bad = []
    for f, line, lv, msg, rest, starred, kw in _log_calls():
        if starred:  # *args 展开无法静态数清
            continue
        extra_kw = [k.arg for k in kw if k.arg != "exc_info" and k.arg is not None]
        if extra_kw:  # logging 关键字参数（extra/stack_info/stacklevel…）
            continue
        need = len(_PCT.findall(msg))
        supplied = len(rest)
        if need != supplied:
            bad.append(f"{f.name}:{line} {lv}({msg[:60]!r}) 需 {need} 实参，传了 {supplied}")
    assert not bad, "日志占位符与实参不匹配：" + "; ".join(bad)


def test_charge_total_debug_lines_are_clean():
    """定点守护：get_charge_total_kwh 的三行 debug 不得再出现 {d}。"""
    src = (IV / "lixiang_auto" / "li_api.py").read_text(encoding="utf-8")
    assert "{d}" not in src
    assert src.count("充电累计量 ct=%s") == 1
