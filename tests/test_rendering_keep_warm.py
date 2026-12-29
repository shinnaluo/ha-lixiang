"""`render_value()` 对 `battery_keep_warm` 的渲染口径（自检第 41 轮）.

信号 `Vehicle.APP.BMS.KeepWarm` 的值是 JSON（`{startTime, endTime}`），
但 `render_value` 里最先命中的分支是：

    if key in ("battery_keep_warm",):
        return "已开启" if val else "已关闭"

「非空即真」——JSON 串恒非空 ⇒ 传感器「电池预热」**永远显示已开启**，
把预热计划关掉也照样显示开着。而后面（「复杂 JSON 信号」段）真正解析
`startTime` 的那个分支永远执行不到（死代码，已删）。

现在的口径（按那个死分支的原意）：
  · dict  → `startTime` 有效才算「已开启」，空/`"0"`/`"--"`/`null` 算「已关闭」
  · 裸标志位（`"1"` / `1` / `"0"` / 小数形态）→ 走 `flag_values.coerce_flag_number`
  · 空串 → 已关闭（信号在、内容为空 = 未设置）
  · 半截 JSON / 认不出的形态 → unknown（不猜）
"""

from __future__ import annotations

import ast
import re
import json
from pathlib import Path

import pytest

import rendering
from rendering import STATE_UNKNOWN, render_value

ON, OFF = "已开启", "已关闭"


def _render(val):
    return render_value("battery_keep_warm", val, {"value": val}, {})


# ───────────────────────────────────────────────────────── dict 形态（主路径）

@pytest.mark.parametrize("start", ["07:30", "7:30", " 07:30 ", "00:00", 730])
def test_start_time_means_on(start):
    raw = json.dumps({"startTime": start, "endTime": "08:30"})
    assert _render(raw) == ON


@pytest.mark.parametrize("start", ["", "  ", "0", "0.0", "--", "null", None, False])
def test_blank_start_time_means_off(start):
    raw = json.dumps({"startTime": start, "endTime": "08:30"})
    assert _render(raw) == OFF


def test_dict_without_start_time_is_off():
    """计划被清空后服务端可能只回 `{}` 或只留 endTime."""
    assert _render(json.dumps({})) == OFF
    assert _render(json.dumps({"endTime": "08:30"})) == OFF


def test_already_parsed_dict_accepted():
    """值偶尔是已解析的 dict（不经过 json.loads）. """
    assert _render({"startTime": "07:30"}) == ON
    assert _render({"startTime": ""}) == OFF


# ────────────────────────────────────────────────── 裸标志位（退路，不回归）

@pytest.mark.parametrize("val", ["1", 1, 1.0, "1.0", " 1 ", "true", "on", True])
def test_flag_forms_mean_on(val):
    """若服务端把该信号退回成裸标志位，也不能掉成 unknown."""
    assert _render(val) == ON


@pytest.mark.parametrize("val", ["0", 0, 0.0, "0.0", "false", "off", False])
def test_flag_forms_mean_off(val):
    assert _render(val) == OFF


# ──────────────────────────────────────────────────────────── 其它形态

def test_empty_string_is_off():
    assert _render("") == OFF


@pytest.mark.parametrize("val", ['{"startTime":', "not-json", '["07:30"]', "N/A"])
def test_unparseable_is_unknown(val):
    assert _render(val) == STATE_UNKNOWN


def test_none_keeps_generic_none(val=None):
    """None 仍走通用「无值」路径（让上层 sticky 回退上次有效值）."""
    assert render_value("battery_keep_warm", None, None, {}) is None


# ───────────────────────────────────────────────────────── 源码守卫

_RENDERING = (Path(__file__).resolve().parents[1]
              / "custom_components" / "lixiang_auto" / "rendering.py")


def _render_body() -> str:
    tree = ast.parse(_RENDERING.read_text(encoding="utf-8"))
    for node in tree.body:
        if isinstance(node, ast.FunctionDef) and node.name == "render_value":
            body = node.body
            if (body and isinstance(body[0], ast.Expr)
                    and isinstance(body[0].value, ast.Constant)
                    and isinstance(body[0].value.value, str)):
                body = body[1:]
            return "\n".join(ast.unparse(stmt) for stmt in body)
    raise AssertionError("rendering.py 里找不到 render_value")


def test_keep_warm_branch_parses_start_time():
    body = _render_body()
    # 分支必须真的解析 startTime / 走归一，而不是裸真值判断
    assert re.search(r"key\s*==\s*['\"]battery_keep_warm['\"]", body), body
    assert "startTime" in body
    assert "_time_text(" in body


def test_no_duplicate_keep_warm_branch():
    """同一个 key 只允许一个分支（原本有两处，上面那处把下面挤成了死代码）."""
    body = _render_body()
    assert body.count("battery_keep_warm") == 1, body
    assert not re.search(r"key\s+in\s*\(\s*['\"]battery_keep_warm['\"]", body), body


def test_no_bare_truthiness_for_keep_warm():
    """不许再出现 `"已开启" if val else "已关闭"` 这种裸真值判断."""
    assert '"已开启" if val else "已关闭"' not in _render_body()
