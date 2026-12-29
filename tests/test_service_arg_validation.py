# -*- coding: utf-8
"""服务入参脏值要给可读错误，不能抛裸异常（自检第 30 轮）。

背景
----
任务大师服务套件的 `conditions` / `actions` 支持「JSON 字符串」形态
（UI 的 object selector 经常给字符串），原来直接 `json.loads(...)`：

  · `create_task` 在 `try` 之前就解析 → 少写一个括号冒上来的是裸
    `JSONDecodeError: Expecting value: line 1 column 1 (char 0)`；
  · `update_task` 那两个 `json.loads` 连 `try` 都没有；
  · 两者都不说是哪个参数错、该填成什么，车主只能看到一屏 traceback。

`get_sentinel_videos` 的 `limit = int(data.get("limit") or 20)`
同理：`"abc"` → 裸 `ValueError`；负数/超大值原样发给服务端。

本轮只改这一类：服务入参解析。统一走 `_service_json_arg` /
`_service_int_arg`，点名参数、给范围/形态提示。
"""
from __future__ import annotations

import ast
import json
from pathlib import Path

_INTEG = Path(__file__).resolve().parent.parent / "custom_components" / "lixiang_auto"


class _HassError(Exception):
    """`HomeAssistantError` 的替身（测试里只关心「抛的是可读错误」）。"""


def _tree() -> ast.Module:
    return ast.parse((_INTEG / "__init__.py").read_text(encoding="utf-8"))


def _func_node(name: str) -> ast.AST:
    for node in ast.walk(_tree()):
        if isinstance(node, ast.FunctionDef) and node.name == name:
            return node
    raise AssertionError("未找到函数 %s" % name)


def _extract(name: str):
    """提取模块级纯函数并 exec（`__init__.py` 无法 import，只能摘函数体）。"""
    node = _func_node(name)
    module = ast.Module(body=[node], type_ignores=[])
    ns: dict = {"json": json, "HomeAssistantError": _HassError}
    exec(compile(module, "<extracted>", "exec"), ns)  # noqa: S102 - 自家纯函数
    return ns[name]


_json_arg = _extract("_service_json_arg")
_int_arg = _extract("_service_int_arg")


class TestJsonArg:
    def test_missing_key_is_none(self):
        assert _json_arg({}, "conditions") is None

    def test_empty_and_blank_string_is_none(self):
        # 原来是 `data.get("conditions") or []`，空串等同「不填」
        assert _json_arg({"conditions": ""}, "conditions") is None
        assert _json_arg({"conditions": "   "}, "conditions") is None

    def test_native_list_passes_through(self):
        src = [{"actionType": "PowerOutlet"}]
        assert _json_arg({"actions": src}, "actions") == src

    def test_json_string_is_parsed(self):
        out = _json_arg({"actions": '[{"actionType": "PowerOutlet"}]'}, "actions")
        assert out == [{"actionType": "PowerOutlet"}]

    def test_bad_json_names_the_argument(self):
        with pytest_raises() as info:
            _json_arg({"actions": '[{"a": 1},'}, "actions")
        msg = str(info.value)
        assert "actions" in msg, "错误文案必须点名参数: %s" % msg
        assert "JSON" in msg
        assert "应为数组" in msg, "要告诉车主该填什么: %s" % msg
        # 原始 JSONDecodeError 只作为 cause，不直接冒给用户
        assert isinstance(info.value.__cause__, ValueError)

    def test_none_value_is_none(self):
        assert _json_arg({"conditions": None}, "conditions") is None


class TestIntArg:
    def test_missing_uses_default(self):
        assert _int_arg({}, "limit", 20, minimum=1, maximum=100) == 20

    def test_blank_uses_default(self):
        assert _int_arg({"limit": ""}, "limit", 20) == 20
        assert _int_arg({"limit": None}, "limit", 20) == 20

    def test_numeric_string_accepted(self):
        assert _int_arg({"limit": "15"}, "limit", 20) == 15

    def test_float_truncates(self):
        assert _int_arg({"limit": 20.7}, "limit", 20) == 20

    def test_dirty_value_names_argument(self):
        with pytest_raises() as info:
            _int_arg({"limit": "abc"}, "limit", 20, minimum=1, maximum=100)
        msg = str(info.value)
        assert "limit" in msg and "整数" in msg, msg
        assert isinstance(info.value.__cause__, ValueError)

    def test_below_minimum(self):
        with pytest_raises() as info:
            _int_arg({"limit": 0}, "limit", 20, minimum=1, maximum=100)
        assert "≥ 1" in str(info.value)

    def test_above_maximum(self):
        with pytest_raises() as info:
            _int_arg({"limit": 999}, "limit", 20, minimum=1, maximum=100)
        assert "≤ 100" in str(info.value)


class TestHandlersUseHelpers:
    """结构守卫：四个调用点都要走统一解析，不许回退成裸 `json.loads` / `int()`。"""

    def _handler(self, name: str) -> ast.AsyncFunctionDef:
        for node in ast.walk(_tree()):
            if isinstance(node, ast.AsyncFunctionDef) and node.name == name:
                return node
        raise AssertionError("未找到服务处理函数 %s" % name)

    def _calls(self, name: str, func: str) -> list[ast.Call]:
        out = []
        for node in ast.walk(self._handler(name)):
            if isinstance(node, ast.Call) and isinstance(node.func, ast.Name) \
                    and node.func.id == func:
                out.append(node)
        return out

    def test_create_task_uses_json_arg(self):
        assert len(self._calls("_handle_create_task", "_service_json_arg")) == 2

    def test_update_task_uses_json_arg(self):
        assert len(self._calls("_handle_update_task", "_service_json_arg")) == 2

    def test_sentinel_videos_uses_int_arg(self):
        calls = self._calls("_handle_get_sentinel_videos", "_service_int_arg")
        assert len(calls) == 1
        kwargs = {k.arg for k in calls[0].keywords}
        assert {"minimum", "maximum"} <= kwargs, "limit 要带范围校验"

    def test_no_bare_json_loads_in_task_handlers(self):
        bad = []
        for name in ("_handle_create_task", "_handle_update_task"):
            for node in ast.walk(self._handler(name)):
                if (isinstance(node, ast.Call)
                        and isinstance(node.func, ast.Attribute)
                        and node.func.attr == "loads"
                        and isinstance(node.func.value, ast.Name)
                        and node.func.value.id == "json"):
                    bad.append((name, node.lineno))
        assert bad == [], "任务服务里仍有裸 json.loads: %s" % bad

    def test_update_task_rejects_non_list(self):
        """`conditions: "3"` 这类能解析但不是数组的值，要在下发前拦住。"""
        handler = self._handler("_handle_update_task")
        strings = [
            n.value for n in ast.walk(handler)
            if isinstance(n, ast.Constant) and isinstance(n.value, str)
        ]
        raised = [
            n for n in ast.walk(handler)
            if isinstance(n, ast.Raise) and n.exc is not None
        ]
        assert raised, "update_task 应对非数组入参抛错"
        assert any("应为数组" in s for s in strings), (
            "update_task 缺少「非数组即报错」守卫: %s" % strings)


def pytest_raises():
    """`pytest.raises` 的轻封装（避免在本文件顶部 import pytest 造成门禁差异）。"""
    import pytest
    return pytest.raises(_HassError)
