# -*- coding: utf-8
"""「唤醒」服务失败必须报错，不能「点了没反应」（自检第 28 轮）。

背景
----
`lixiang_auto.wakeup` 原来对失败只做两件事：

  · 没有 `li_api` 的条目（无密码登录）→ `continue`，什么都不说
  · `api.wakeup()` 抛错 → 只 `_LOGGER.error("唤醒失败: %s", err)`

服务调用本身一律正常返回。于是：

  · 开发工具 → 调用服务后没有任何错误提示，车主以为已经唤醒了
  · 自动化 → 调用永远「成功」，车其实还在睡，后续读到的还是旧车况

现在把每个匹配条目的结果收齐，`_wakeup_failure_message()` 汇总成一句
可读原因，非空就抛 `HomeAssistantError`。
"""
from __future__ import annotations

import ast
from pathlib import Path

_INTEG = Path(__file__).resolve().parent.parent / "custom_components" / "lixiang_auto"


def _tree() -> ast.Module:
    return ast.parse((_INTEG / "__init__.py").read_text(encoding="utf-8"))


def _func(name: str) -> ast.AST:
    for node in ast.walk(_tree()):
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) and node.name == name:
            return node
    raise AssertionError("未找到函数 %s" % name)


def _aggregate():
    """提取模块级纯函数 `_wakeup_failure_message` 并 exec（无外部依赖）。"""
    node = _func("_wakeup_failure_message")
    module = ast.Module(body=[node], type_ignores=[])
    ns: dict = {}
    exec(compile(module, "<extracted>", "exec"), ns)  # noqa: S102 - 测试内提取自家纯函数
    return ns["_wakeup_failure_message"]


def _calls(node: ast.AST, name: str) -> list[ast.Call]:
    out = []
    for sub in ast.walk(node):
        if isinstance(sub, ast.Call) and isinstance(sub.func, ast.Name) and sub.func.id == name:
            out.append(sub)
    return out


def _appends_results(stmts) -> bool:
    """这些语句里是否出现 `results.append(...)`（失败要入账，不能只打日志）。"""
    for stmt in stmts:
        for sub in ast.walk(stmt):
            if (isinstance(sub, ast.Call)
                    and isinstance(sub.func, ast.Attribute)
                    and sub.func.attr == "append"
                    and isinstance(sub.func.value, ast.Name)
                    and sub.func.value.id == "results"):
                return True
    return False


# ---------------------------------------------------------------------------
# ① 汇总文案（真实执行）
# ---------------------------------------------------------------------------

class TestWakeupFailureMessage:
    def test_no_entry_matched(self):
        msg = _aggregate()([])
        assert msg and "没有可唤醒的车辆条目" in msg
        assert "vin" in msg          # 告诉车主该检查什么

    def test_all_ok_is_silent(self):
        f = _aggregate()
        assert f([{"vin": "V1", "status": "woken"},
                  {"vin": "V2", "status": "woken"}]) is None

    def test_all_failed_points_at_error(self):
        msg = _aggregate()([
            {"vin": "V1", "error": "HTTP 503 服务不可用"},
        ])
        assert msg and msg.startswith("唤醒失败：")
        assert "HTTP 503" in msg

    def test_partial_failure_names_vins(self):
        msg = _aggregate()([
            {"vin": "V1", "status": "woken"},
            {"vin": "V2", "error": "access_denied"},
        ])
        assert msg and "access_denied" in msg
        assert "V2" in msg           # 多车要点名是哪个 VIN
        assert "1/2" in msg

    def test_empty_error_falls_back(self):
        msg = _aggregate()([{"vin": "V1", "error": ""}])
        assert msg and "未知错误" in msg

    def test_no_credentials_reason_is_actionable(self):
        msg = _aggregate()([{"vin": "V1", "error": "该条目没有 API 客户端（无密码登录？）"}])
        assert msg and "无密码登录" in msg


# ---------------------------------------------------------------------------
# ② 处理函数结构（源码守卫）
# ---------------------------------------------------------------------------

class TestWakeupHandlerSurfacesErrors:
    def test_handler_uses_aggregator_and_raises(self):
        node = _func("_handle_wakeup")
        assert _calls(node, "_wakeup_failure_message"), "handler 必须走汇总函数"
        raises = [n for n in ast.walk(node) if isinstance(n, ast.Raise)]
        assert raises, "handler 必须把失败抛出，不能只打日志"
        assert any(
            isinstance(r.exc, ast.Call)
            and isinstance(r.exc.func, ast.Name)
            and r.exc.func.id == "HomeAssistantError"
            for r in raises
        ), "失败要以 HomeAssistantError 抛出（自动化能感知）"

    def test_entry_without_api_is_counted_not_silently_skipped(self):
        node = _func("_handle_wakeup")
        branches = [
            n for n in ast.walk(node)
            if isinstance(n, ast.If)
            and isinstance(n.test, ast.Compare)
            and isinstance(n.test.left, ast.Name)
            and n.test.left.id == "api"
        ]
        assert branches, "缺少 api 判空分支"
        assert any(_appends_results(b.body) for b in branches), (
            "没有 li_api 的条目必须计入失败（否则调用方仍看到「成功」）"
        )

    def test_send_failure_is_recorded(self):
        node = _func("_handle_wakeup")
        handlers = [n for n in ast.walk(node) if isinstance(n, ast.Try)]
        assert handlers, "缺少 try/except"
        assert any(
            _appends_results(h.body) for t in handlers for h in t.handlers
        ), "唤醒失败的异常分支必须写进 results，不能只打日志"
