"""防回归：集成源码里不允许同一作用域内重复定义同名函数（pyflakes F811）。

★ 2026-12-26（自检第 3 轮）
  背景：`li_api.py` 里 `LiApiClient.probe_send_command` 被定义了 **4 次**，
  前 3 份分别是 1759 字节的**逐字复制**，第 4 份才是真的（多了「LiMesh 已启用
  → 跳过 HTTP 探测」的守卫）。Python 只保留最后一份，于是：
    · 谁改前 3 份里任何一份，都不会生效，且不会有任何报错；
    · 代码里看着"已经有守卫/没守卫"两种版本并存，review 时极易误判；
    · 每份都带 `describe` 用的 220 字符 raw，纯属体积浪费。
  这类重复大多是多次合并时 `git merge` 把同一段两边都留下造成的。
"""
from __future__ import annotations

import ast
from pathlib import Path

import pytest

_INTEG = Path(__file__).resolve().parent.parent / "custom_components" / "lixiang_auto"
_SCOPES = (ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef)


def _duplicates() -> list[tuple[str, str, str, list[int]]]:
    """返回 (文件, 作用域名, 函数名, 行号列表)——所有重复定义。"""
    out: list[tuple[str, str, str, list[int]]] = []
    for path in sorted(_INTEG.rglob("*.py")):
        tree = ast.parse(path.read_text(encoding="utf-8"))
        scopes = [tree] + [n for n in ast.walk(tree) if isinstance(n, _SCOPES)]
        for scope in scopes:
            seen: dict[str, list[int]] = {}
            for node in getattr(scope, "body", []):
                if isinstance(node, _SCOPES):
                    seen.setdefault(node.name, []).append(node.lineno)
            for name, lines in seen.items():
                if len(lines) > 1:
                    out.append((path.relative_to(_INTEG.parent.parent).as_posix(),
                                getattr(scope, "name", "<module>"), name, lines))
    return out


def test_no_duplicate_function_definitions():
    dups = _duplicates()
    assert not dups, "同一作用域重复定义同名函数（只会保留最后一份）：\n" + "\n".join(
        f"  {f} {scope}.{name} @ {lines}" for f, scope, name, lines in dups
    )


def test_probe_send_command_defined_once():
    """定点守护：本次修掉的那处（4 份 → 1 份）。"""
    src = (_INTEG / "li_api.py").read_text(encoding="utf-8")
    tree = ast.parse(src)
    counts = {}
    for node in ast.walk(tree):
        if isinstance(node, ast.FunctionDef):
            counts[node.name] = counts.get(node.name, 0) + 1
    assert counts["probe_send_command"] == 1
    # 保留的必须是带 LiMesh 守卫的那份
    assert "LiMesh 已启用，跳过 HTTP 车控探测" in src
