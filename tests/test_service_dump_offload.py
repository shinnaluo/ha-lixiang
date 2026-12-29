# -*- coding: utf-8
"""服务写盘不得阻塞事件循环（自检第 29 轮）。

背景
----
`lixiang_auto.dump_ability` 把能力表 JSON 直接 `out.write_text(...)`：

  · 落盘内容是「完整车型能力表 + features + capability_view 逐项 + 整车配置」，
    序列化（`json.dumps`）加文件写入全在事件循环里同步完成；
  · HA 会记 `Detected blocking call to open inside the event loop`，
    期间所有实体更新、自动化、前端请求都被卡住；
  · 兄弟服务 `dump_realtime_state` 早已把 `json.dumps + write_text` 包进
    `_write()` 再 `async_add_executor_job` —— 两个诊断服务口径不一致。

本轮只改这一类：服务处理函数（`_handle_*`）里不允许有「顶层同步文件 IO」，
写盘一律进 executor。
"""
from __future__ import annotations

import ast
from pathlib import Path

_INTEG = Path(__file__).resolve().parent.parent / "custom_components" / "lixiang_auto"

# 事件循环里不该出现的同步文件操作（读/写/建目录/裸 open）
_BLOCKING_ATTRS = frozenset({
    "write_text", "write_bytes", "read_text", "read_bytes",
    "mkdir", "touch", "unlink", "rename", "replace",
})
_BLOCKING_NAMES = frozenset({"open"})


def _tree() -> ast.Module:
    return ast.parse((_INTEG / "__init__.py").read_text(encoding="utf-8"))


def _handler(name: str) -> ast.AsyncFunctionDef:
    for node in ast.walk(_tree()):
        if isinstance(node, ast.AsyncFunctionDef) and node.name == name:
            return node
    raise AssertionError("未找到服务处理函数 %s" % name)


def _top_level_nodes(func: ast.AST) -> list[ast.AST]:
    """返回 `func` 自身的节点（不下钻到嵌套函数/类的内部）。"""
    out = [func]

    def _walk(node: ast.AST) -> None:
        for child in ast.iter_child_nodes(node):
            if isinstance(child, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
                out.append(child)      # 记录定义本身，但不进其函数体
                continue
            out.append(child)
            _walk(child)

    _walk(func)
    return out


def _blocking_io_calls(func: ast.AST) -> list[str]:
    """`func` 顶层（不含嵌套函数体）里的同步文件 IO 调用描述。"""
    hits: list[str] = []
    for node in _top_level_nodes(func):
        if not isinstance(node, ast.Call):
            continue
        f = node.func
        if isinstance(f, ast.Attribute) and f.attr in _BLOCKING_ATTRS:
            hits.append("%s() 行 %s" % (f.attr, getattr(node, "lineno", "?")))
        elif isinstance(f, ast.Name) and f.id in _BLOCKING_NAMES:
            hits.append("%s() 行 %s" % (f.id, getattr(node, "lineno", "?")))
    return hits


def _nested_writers(func: ast.AST) -> dict[str, ast.AST]:
    """处理函数内定义的嵌套函数（按名索引），用来确认它们确实被扔进 executor。"""
    out: dict[str, ast.AST] = {}
    for node in _top_level_nodes(func):
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) and node is not func:
            out[node.name] = node
    return out


def _executor_job(func: ast.AST) -> list[ast.AST]:
    """`hass.async_add_executor_job(...)` 的参数节点（await 或裸调用都算）。"""
    out: list[ast.AST] = []
    for node in _top_level_nodes(func):
        if not isinstance(node, ast.Call):
            continue
        f = node.func
        name = f.attr if isinstance(f, ast.Attribute) else getattr(f, "id", "")
        if name == "async_add_executor_job":
            out.extend(node.args)
    return out


def _call_attrs(node: ast.AST) -> set[str]:
    return {
        n.func.attr
        for n in ast.walk(node)
        if isinstance(n, ast.Call) and isinstance(n.func, ast.Attribute)
    }


class TestDumpAbilityOffload:
    def test_no_top_level_blocking_io(self):
        hits = _blocking_io_calls(_handler("_handle_dump_ability"))
        assert hits == [], "dump_ability 仍在事件循环里做同步文件 IO: %s" % hits

    def test_write_goes_through_executor(self):
        handler = _handler("_handle_dump_ability")
        writers = _nested_writers(handler)
        assert writers, "dump_ability 应把写盘包进嵌套函数再交给 executor"
        job_args = _executor_job(handler)
        passed = {
            a.id for a in job_args if isinstance(a, ast.Name)
        }
        assert passed & set(writers), (
            "executor 未收到写盘函数，实际传入: %s" % sorted(passed))
        picked = next(n for n in writers.values() if n.name in passed)
        # 序列化 + 落盘都要在 executor 里，不能留在事件循环
        assert "dumps" in _call_attrs(picked), "json.dumps 应和 write_text 一起进 executor"
        assert "write_text" in _call_attrs(picked), "write_text 应在 executor 里执行"


class TestRealtimeStateStillOffloaded:
    """兄弟服务本来就是对的，锁住别回退。"""

    def test_no_top_level_blocking_io(self):
        hits = _blocking_io_calls(_handler("_handle_dump_realtime_state"))
        assert hits == [], "dump_realtime_state 回退成事件循环写盘: %s" % hits


class TestAllServiceHandlersOffloadIO:
    """全量守卫：任何 `_handle_*` 服务处理函数都不许顶层同步文件 IO。"""

    def test_handlers_have_no_blocking_io(self):
        bad: list[str] = []
        for node in ast.walk(_tree()):
            if (isinstance(node, ast.AsyncFunctionDef)
                    and node.name.startswith("_handle_")):
                hits = _blocking_io_calls(node)
                if hits:
                    bad.append("%s: %s" % (node.name, hits))
        assert bad == [], "服务处理函数内联同步文件 IO: %s" % bad
