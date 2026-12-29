"""`resultCode` 形态归一（自检第 58 轮）.

`send_vehicle_command` / `_sync_update` 原来在三个位置各写一份字面白名单：
  · 同步路径（无 operationId） `code in ("", RVC_SUCCESS_CODE, "0", "200")`
  · 轮询失败分支            `code not in ("", "0", RVC_SUCCESS_CODE)`（漏 "200"）
  · 轮询成功分支            `code == RVC_SUCCESS_CODE`
服务端同族接口已实证会回浮点形态（第 56 轮 LiMesh 回执码 `0.0`），
`str(5.0)` = `"5.0"` 既不在成功码集合里、也不等于 `"5"` ——「同步结果」那条路径
会把**成功**的命令判成明确失败抛给用户。

本文件锁住：
1. `_rvc_code` 认哪些形态、认不出时不猜；
2. 成功码集合只有一份（`RVC_OK_CODES`），三处判定都走它；
3. 同步 / 轮询 / `_sync_update` 三条路径对 `5.0`、`"0.0"`、`2001.0` 的结论。
"""

from __future__ import annotations

import ast
from pathlib import Path
from unittest.mock import MagicMock

import pytest

from .test_hmi_platform_mesh import _load_li_api

PKG = Path(__file__).resolve().parents[1] / "custom_components" / "lixiang_auto"
SRC = (PKG / "li_api.py").read_text(encoding="utf-8")


@pytest.fixture(scope="module")
def li_api():
    return _load_li_api()


def _strip_docstrings(tree: ast.AST) -> ast.AST:
    for node in ast.walk(tree):
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef,
                             ast.Module)):
            body = getattr(node, "body", [])
            if (body and isinstance(body[0], ast.Expr)
                    and isinstance(body[0].value, ast.Constant)
                    and isinstance(body[0].value.value, str)):
                node.body = body[1:] or [ast.Pass()]
    return tree


class _Guard:
    """MagicMock 会把 `assert_current` 当成「断言方法」拒绝，用最小桩替代。"""

    def snapshot(self) -> str:
        return "ticket"

    def assert_current(self, _ticket) -> None:
        pass


def _api(li_api, *, resp=None, mesh: bool = False):
    class _Api(li_api.LiApiClient):
        @property
        def mesh_enabled(self):
            return mesh

    api = object.__new__(_Api)
    api._vin = "TESTVIN0000000001"
    api._guard = _Guard()
    api._get_mesh_token = MagicMock(return_value="tok")
    api._signed_call = MagicMock(return_value=dict(resp or {}))
    return api


class _FakeTime:
    """把 li_api 里的 `time.time/time.sleep` 换成可推进的假时钟。"""

    def __init__(self) -> None:
        self.now = 0.0

    def time(self) -> float:
        return self.now

    def sleep(self, secs: float) -> None:
        self.now += float(secs)


# ---------- 1. 形态归一 ----------

@pytest.mark.parametrize("raw,expected", [
    (5, "5"),
    (5.0, "5"),
    ("5", "5"),
    (" 5 ", "5"),
    ("5.0", "5"),
    ("5.000", "5"),
    (0, "0"),
    (0.0, "0"),
    ("0.00", "0"),
    (200, "200"),
    (2001, "2001"),
    (2001.0, "2001"),
    (-1, "-1"),
    ("-1.0", "-1"),
    (None, ""),
    ("", ""),
    ("   ", ""),
    ("SUCCESS", "SUCCESS"),
    ("N/A", "N/A"),
    (True, "true"),
    (False, "false"),
    ({"code": 5}, "{'code': 5}"),
])
def test_rvc_code_forms(li_api, raw, expected):
    assert li_api._rvc_code(raw) == expected


@pytest.mark.parametrize("raw", ["", "0", "0.0", 0, 0.0, "200", 200, "5", "5.0",
                                 " 5 ", 5.0, "5.000", None])
def test_ok_codes_accepted(li_api, raw):
    assert li_api._rvc_code_is_ok(raw) is True


@pytest.mark.parametrize("raw", [7, "7", "2001", "2001.0", "-1", "N/A",
                                 "SUCCESS", True, False, "7.0"])
def test_non_ok_codes_rejected(li_api, raw):
    assert li_api._rvc_code_is_ok(raw) is False


def test_ok_code_set_single_source(li_api):
    """成功码集合只有一份，且包含三个历史白名单的并集。"""
    assert li_api.RVC_OK_CODES == ("", "0", "200", li_api.RVC_SUCCESS_CODE)


# ---------- 2. 三处判定都走同一个入口 ----------

def test_all_result_sites_use_shared_helper():
    """同步 / 轮询失败 / 轮询成功 / _sync_update 四处都归一，不再各写白名单。"""
    assert SRC.count("_rvc_code_is_ok(") >= 4  # 定义 1 + 调用 ≥3
    for stale in (
        'code in ("", RVC_SUCCESS_CODE, "0", "200")',
        'code not in ("", "0", RVC_SUCCESS_CODE)',
        'code in ("", "0", RVC_SUCCESS_CODE, "200")',
    ):
        assert stale not in SRC, f"旧的字面白名单还在: {stale}"


def test_docstring_free_source_keeps_no_str_code_compare():
    """`str(_first_of(... "resultCode" ...))` 这种原始串比较不得回归。"""
    tree = _strip_docstrings(ast.parse(SRC))
    bad = []
    for node in ast.walk(tree):
        if not isinstance(node, ast.Call):
            continue
        if not isinstance(node.func, ast.Name) or node.func.id != "str":
            continue
        for arg in node.args:
            if (isinstance(arg, ast.Call)
                    and isinstance(arg.func, ast.Name)
                    and arg.func.id == "_first_of"):
                bad.append(ast.unparse(node))
    assert not bad, f"resultCode 仍在用 str() 直接拼比较: {bad}"


# ---------- 3. 同步路径（无 operationId） ----------

@pytest.mark.parametrize("code,expect_ok", [
    (5.0, True),
    ("5.0", True),
    (" 5 ", True),
    (0.0, True),
    ("0", True),
    (200, True),
    ("", True),          # 服务端没给错误码
    (None, True),
    (2001, False),
    ("2001.0", False),
    ("N/A", False),
])
def test_sync_path_codes(li_api, code, expect_ok):
    resp = {"vin": "v", "commandKey": "k"}
    if code is not None:
        resp["resultCode"] = code
    api = _api(li_api, resp=resp, mesh=False)
    out = api.send_vehicle_command("k", {}, poll=False)
    assert out["ok"] is expect_ok
    assert out["definitive"] is True
    assert out["resultCode"] == li_api._rvc_code(code)


# ---------- 4. 轮询路径 ----------

def test_poll_float_success_code(li_api, monkeypatch):
    """`resultCode: 5.0` 以前落进「明确失败」，其实命令成功。"""
    api = _api(li_api, mesh=False)
    api._signed_call = MagicMock(side_effect=[
        {"operationId": "op-1"},                       # send-command
        {"resultCode": 5.0},                           # 结果查询
    ])
    monkeypatch.setattr(li_api, "time", _FakeTime())
    out = api.send_vehicle_command("k", {}, timeout=5.0)
    assert out["ok"] is True
    assert out["definitive"] is True
    assert out["resultCode"] == "5"


def test_poll_float_zero_with_state_is_not_failure(li_api, monkeypatch):
    """`resultCode: "0.0"` + state=success 以前被判成明确失败。"""
    api = _api(li_api, mesh=False)
    api._signed_call = MagicMock(side_effect=[
        {"operationId": "op-1"},
        {"resultCode": "0.0", "state": "success"},
    ])
    monkeypatch.setattr(li_api, "time", _FakeTime())
    out = api.send_vehicle_command("k", {}, timeout=5.0)
    assert out["ok"] is True
    assert out["definitive"] is True


def test_poll_definitive_failure_kept(li_api, monkeypatch):
    api = _api(li_api, mesh=False)
    api._signed_call = MagicMock(side_effect=[
        {"operationId": "op-1"},
        {"resultCode": "2001.0", "msg": "车辆未就绪"},
    ])
    monkeypatch.setattr(li_api, "time", _FakeTime())
    out = api.send_vehicle_command("k", {}, timeout=5.0)
    assert out["ok"] is False
    assert out["definitive"] is True
    assert out["resultCode"] == "2001"


def test_poll_unknown_code_truncates_to_no_verdict(li_api, monkeypatch):
    """「0.0 且没有 state」= 还没到终态 → 只能报「未确认」，不能报失败。"""
    api = _api(li_api, mesh=False)
    api._signed_call = MagicMock(side_effect=(
        [{"operationId": "op-1"}] + [{"resultCode": "0.0"}] * 40
    ))
    monkeypatch.setattr(li_api, "time", _FakeTime())
    out = api.send_vehicle_command("k", {}, timeout=5.0)
    assert out["ok"] is False
    assert out["definitive"] is False
    assert "未拿到结果" in out["msg"]


def test_poll_200_is_not_definitive_failure(li_api, monkeypatch):
    """`200` 在同步路径算成功码，轮询里也不该变成「明确失败」。"""
    api = _api(li_api, mesh=False)
    api._signed_call = MagicMock(side_effect=(
        [{"operationId": "op-1"}] + [{"resultCode": 200}] * 40
    ))
    monkeypatch.setattr(li_api, "time", _FakeTime())
    out = api.send_vehicle_command("k", {}, timeout=5.0)
    assert out["ok"] is False
    assert out["definitive"] is False


# ---------- 5. _sync_update（充电上限 / 电池预热 / 预约空调） ----------

@pytest.mark.parametrize("code,expect_ok", [
    (0.0, True),
    ("0.0", True),
    (5.0, True),
    ("200", True),
    ("", True),
    (7, False),
    ("7.0", False),
    ("N/A", False),
])
def test_sync_update_codes(li_api, code, expect_ok):
    api = _api(li_api, resp={"resultCode": code}, mesh=False)
    out = api._sync_update("/x", {}, "充电上限")
    assert out["ok"] is expect_ok
    assert out["resultCode"] == li_api._rvc_code(code)
