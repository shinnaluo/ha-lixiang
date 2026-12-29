"""第 56 轮：LiMesh 执行回执的 ``code`` / ``success`` 形态归一。

服务端数值字段会以 ``0.0``（JSON 浮点）或 ``"0.0"``（字符串）回来（本 fork 已在
Hpcm / 门锁 / 冰箱 / 预约时段上实证同一现象）。旧实现用 ``str(code) == "0"``
判成功，于是

* ``code=0.0, success=true`` 的**成功回执**落空 → 走失败分支 → 抛
  「LiMesh 车辆执行失败」（明明执行成功，用户看到失败）；
* ``code=3029.0``（场景模式进行中）同样落空 → 被判失败而不是继续等 done；
* ``success`` 若是 ``"true"`` / ``1`` 而不是 JSON bool，成功回执也落空。

这里锁住 ``_code_int`` / ``_flag_state`` 的形态矩阵，以及 ``result()`` 在各形态下
的结论：成功不误判失败、进行中不误判失败、明确失败仍失败、认不出的码不猜成功。

★ 2026-12-27（自检第 60 轮）：这两个助手的实现在 ``limesh/codes.py``（网关发现 /
IoT2 KMS 授权 / 签名派生共用一份），``client`` 只做别名；下面的「单一定义」守卫
随之指向实现所在模块，并要求 client 里不得再出现函数定义。
"""

import ast
import copy
import json
from pathlib import Path

import pytest

# CI 里若没装 cryptography/requests，跳过而不是 collection error（与 test_limesh 同）
pytest.importorskip("cryptography")
pytest.importorskip("requests")

from limesh import client


def event(job, kind, payload):
    """构造一条 _jobList_ 回执（payload 走 JSON 字符串，与真实报文同形）。"""
    return [
        ["_jobList_", [job, [kind, None, json.dumps(payload)]]],
        1,
        "src",
        "node",
    ]


def object_event(job, kind, payload):
    """payload 直接是 dict（App/中继另一种形态）。"""
    return [["_jobList_", [job, [kind, None, payload]]], 1, "src", "node"]


# ---------------------------------------------------------------- _code_int


@pytest.mark.parametrize(
    ("value", "expected"),
    [
        (0, 0),
        (0.0, 0),
        ("0", 0),
        ("0.0", 0),
        (" 0 ", 0),
        (" 0.0 ", 0),
        ("+0", 0),
        ("00", 0),
        ("000.0", 0),
        (3029, 3029),
        (3029.0, 3029),
        ("3029.0", 3029),
        (" 3029 ", 3029),
        ("3029.000", 3029),
        (2001, 2001),
        ("2001.0", 2001),
        (-5, -5),
        ("-5", -5),
        ("-5.0", -5),
        (True, None),
        (False, None),
        (None, None),
        ("", None),
        ("  ", None),
        ("abc", None),
        ("N/A", None),
        ("--", None),
        (1.5, None),
        ("1.5", None),
        ("0.5", None),
        (float("nan"), None),
    ],
)
def test_code_int_forms(value, expected):
    assert client._code_int(value) == expected


def test_code_int_no_float_side_effect():
    """浮点码不能被截断成整数（1.5 不是「码」）。"""
    assert client._code_int(1.999) is None
    assert client._code_int("-1.5") is None


# -------------------------------------------------------------- _flag_state


@pytest.mark.parametrize(
    ("value", "expected"),
    [
        (True, True),
        (False, False),
        (1, True),
        (0, False),
        (0.0, False),
        (1.0, True),
        ("true", True),
        ("TRUE", True),
        ("1", True),
        ("on", True),
        ("yes", True),
        ("false", False),
        ("FALSE", False),
        ("0", False),
        ("off", False),
        ("no", False),
        (None, None),
        ("", None),
        ("  ", None),
        ("maybe", None),
        ("N/A", None),
        (float("nan"), None),
    ],
)
def test_flag_state_forms(value, expected):
    assert client._flag_state(value) is expected


# ---------------------------------------------------------------------- result


@pytest.mark.parametrize(
    "payload",
    [
        {"code": 0, "success": True},
        {"code": 0.0, "success": True},
        {"code": "0", "success": True},
        {"code": "0.0", "success": True},
        {"code": " 0 ", "success": True},
        {"code": 0.0, "success": "true"},
        {"code": 0.0, "success": 1},
    ],
)
def test_result_done_success_forms(payload):
    """成功回执的各种数值形态都必须判成功（旧实现只认 str(code)=="0"）。"""
    assert client.result([event("id", "done", payload)], "id") is True


@pytest.mark.parametrize(
    "payload",
    [
        {"code": 0, "success": True},
        {"code": 0.0, "success": True},
        {"code": "0.0", "success": True},
    ],
)
def test_result_progress_success_forms(payload):
    """空调/座椅类命令可以只有一条 progress 成功回执、没有 done。"""
    assert client.result([event("id", "progress", payload)], "id") is True


@pytest.mark.parametrize(
    "payload",
    [
        {"code": 3029, "success": True},
        {"code": 3029.0, "success": True},
        {"code": "3029.0", "success": True},
        {"code": " 3029 ", "success": True},
    ],
)
def test_result_xmode_progress_forms_wait(payload):
    """3029 进行中的各种形态都只是「继续等」，不是失败。"""
    assert client.result([event("id", "progress", payload)], "id") is False
    assert client.result(
        [event("id", "progress", payload),
         event("id", "done", {"code": 0.0, "success": True})], "id") is True


@pytest.mark.parametrize(
    ("payload", "expected_code"),
    [
        ({"code": 2001, "msg": "车辆已启动，不支持远程拍照"}, 2001),
        ({"code": 2001.0, "msg": "车辆已启动，不支持远程拍照"}, 2001),
        ({"code": "2001.0", "msg": "车辆已启动，不支持远程拍照"}, 2001),
        ({"code": " 2001 ", "msg": "x"}, 2001),
    ],
)
def test_result_failure_code_forms(payload, expected_code):
    """失败码同样带数值形态：码要归一后透出，msg 仍只进 detail。"""
    with pytest.raises(client.ControlError) as err:
        client.result([event("id", "done", payload)], "id")
    assert err.value.code == expected_code
    assert "车辆已启动" not in str(err.value)
    assert err.value.detail == payload["msg"]


def test_result_success_explicitly_false_is_failure():
    """code 归一成 0 但 success 明确为假 → 仍是失败（不因码好看就当成功）。"""
    with pytest.raises(client.ControlError) as err:
        client.result([event("id", "done", {"code": 0.0, "success": False})], "id")
    assert err.value.code == 0
    with pytest.raises(client.ControlError):
        client.result([event("id", "done", {"code": 0, "success": "0"})], "id")


def test_result_unrecognized_code_is_failure_not_success():
    """认不出的码不猜成功，按失败处理（沿用原口径，只归一形态不归一语义）。"""
    with pytest.raises(client.ControlError) as err:
        client.result([event("id", "done", {"code": "VEHICLE_FAILED"})], "id")
    assert err.value.code is None


def test_result_done_without_code_is_unknown():
    """done 但没带 code → 结果未知（保持 ValueError，不擅自判成功/失败）。"""
    with pytest.raises(ValueError):
        client.result([event("id", "done", {"msg": "no code"})], "id")


def test_result_code_zero_without_success_flag_is_unknown():
    """code=0 但没有 success 字段 → 仍按「未知」处理（不扩到「码对就算成功」）。"""
    with pytest.raises(ValueError):
        client.result([event("id", "done", {"code": 0.0})], "id")


def test_result_object_payload_forms():
    """payload 直接是 dict（不经 json.loads）时同样归一。"""
    assert client.result([object_event("id", "done", {"code": 0.0, "success": True})],
                         "id") is True
    with pytest.raises(client.ControlError):
        client.result([object_event("id", "done", {"code": 2001.0, "msg": "x"})], "id")


# ------------------------------------------------------------------ 源码守卫


def _no_doc(node):
    """剥 docstring 再 unparse —— 说明文字里提到旧写法不算「代码还在用」。"""
    node = copy.deepcopy(node)
    body = list(getattr(node, "body", []))
    if (body and isinstance(body[0], ast.Expr)
            and isinstance(body[0].value, ast.Constant)
            and isinstance(body[0].value.value, str)):
        node.body = body[1:] or [ast.Pass()]
    return ast.unparse(node)


def _tree():
    path = client.__file__
    with open(path, encoding="utf-8") as handle:
        return ast.parse(handle.read())


def codes_ref():
    from limesh import codes

    return codes


def _codes_tree():
    from limesh import codes

    return ast.parse(Path(codes.__file__).read_text(encoding="utf-8"))


def test_helpers_are_module_level():
    """实现只在 ``limesh/codes.py``；client 用别名引用（调用点不变）。"""
    tree = _codes_tree()
    names = {node.name for node in tree.body if isinstance(node, ast.FunctionDef)}
    assert {"code_int", "flag_state", "code_is_ok"} <= names
    assert client._code_int is codes_ref().code_int


def test_result_uses_helpers_and_no_str_compare():
    func = next(
        node for node in _tree().body
        if isinstance(node, ast.FunctionDef) and node.name == "result"
    )
    src = _no_doc(func)
    assert "_code_int(" in src and "_flag_state(" in src
    assert 'str(code)' not in src
    assert '"0"' not in src and '"3029"' not in src


def test_single_definition():
    """同一个助手只允许一份实现（codes.py 各一份，client 不得再定义）。"""
    codes_tree = _codes_tree()
    for name in ("code_int", "flag_state", "code_is_ok"):
        count = sum(
            1 for node in ast.walk(codes_tree)
            if isinstance(node, ast.FunctionDef) and node.name == name
        )
        assert count == 1
    client_names = {
        node.name for node in ast.walk(_tree())
        if isinstance(node, ast.FunctionDef)
    }
    assert not client_names & {"_code_int", "_flag_state", "code_int", "flag_state"}
