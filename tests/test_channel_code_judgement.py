"""非 li_api 通道的「响应码 / 成功标志」判定（自检第 60 轮）。

第 56 轮规范了 LiMesh 回执码、第 59 轮规范了 li_api 的 HTTP 顶层 code，但还有
三处各写一套原始值比较：`limesh/gns.py`（`type(code) is not int or code != 0`）、
`limesh/official.py`（`str(body.get("code")) != "0"` + `not body.get("success")`）、
`key_suite.py`（`j.get("code") != 0`）。本模块锁住：

  1. `limesh/codes.py` 是唯一实现（`code_int` / `flag_state` / `code_is_ok`）；
  2. 网关发现对 ``0`` / ``0.0`` / ``"0"`` / ``"0.0"`` / ``" 0 "`` 都取自服务端
     地址（旧实现会静默回落 DEFAULT_GATEWAY 且不报错）；
  3. IoT2 KMS 授权对 ``"0"`` / ``0.0`` 放行，而 ``success`` 为 ``"false"`` /
     ``"0"`` / 缺失时拒绝（旧实现两个方向都错）；
  4. 签名身份派生对 ``"0"`` / ``0.0`` 通过 code 门、非 dict 响应抛
     `IdentityDeriveError` 而不是裸 AttributeError；
  5. 源码守卫：三处不得再出现原始值比较。
"""

from __future__ import annotations

import ast
import importlib.util
import json
import sys
import types
from pathlib import Path
from urllib.error import URLError

import pytest
from limesh import codes, gns, official

INTEG = Path(__file__).resolve().parent.parent / "custom_components" / "lixiang_auto"
VIN = "ABCDEFGH012345678"

# --------------------------------------------------------------- codes 形态表

CODE_INT_CASES = [
    (0, 0),
    (0.0, 0),
    ("0", 0),
    ("0.0", 0),
    (" 0 ", 0),
    ("0.000", 0),
    ("+0", 0),
    ("-0", 0),
    ("000", 0),
    (3029, 3029),
    ("3029.0", 3029),
    (-7, -7),
    (-7.0, -7),
    (True, None),
    (False, None),
    (None, None),
    ("", None),
    ("   ", None),
    ("N/A", None),
    ("SUCCESS", None),
    ("0.5", None),
    (1.5, None),
    ("1.999", None),
    ("-1.5", None),
    (float("nan"), None),
    (float("inf"), None),
]


@pytest.mark.parametrize("value,expected", CODE_INT_CASES)
def test_code_int_forms(value, expected):
    assert codes.code_int(value) == expected


@pytest.mark.parametrize(
    "value,expected",
    [
        (0, True),
        (0.0, True),
        ("0", True),
        ("0.0", True),
        (" 0 ", True),
        ("0.000", True),
        ("000", True),
        (100105, False),
        ("100105", False),
        (200, False),
        (-1, False),
        (True, False),
        ("", False),
        ("N/A", False),
        ("SUCCESS", False),
        ("0.5", False),
    ],
)
def test_code_is_ok_forms(value, expected):
    assert codes.code_is_ok(value, allow_missing=False) is expected


def test_code_is_ok_missing_field():
    """缺 code 字段：默认按成功（老接口有直接回 data 的），显式 False 时按失败。"""
    assert codes.code_is_ok(None) is True
    assert codes.code_is_ok(None, allow_missing=False) is False


@pytest.mark.parametrize(
    "value,expected",
    [
        (True, True),
        (False, False),
        (1, True),
        (0, False),
        (2.0, True),
        (0.0, False),
        ("true", True),
        ("TRUE ", True),
        ("1", True),
        ("on", True),
        ("yes", True),
        ("open", True),
        ("false", False),
        ("0", False),
        ("off", False),
        ("no", False),
        ("closed", False),
        ("", None),
        ("N/A", None),
        (None, None),
        (float("nan"), None),
    ],
)
def test_flag_state_forms(value, expected):
    assert codes.flag_state(value) is expected


def test_client_aliases_share_one_implementation():
    """client 只用 codes 的实现（保留旧名），不再自带一份。"""
    from limesh import client

    assert client._code_int is codes.code_int
    assert client._flag_state is codes.flag_state


# ---------------------------------------------------------------- gns 网关发现

DATA = {
    "serviceList": [
        {
            "serviceName": gns.SERVICE,
            "serviceInstanceList": [
                {"addressInfo": [{"host": "GW.Chehejia.com.", "port": 11026}]},
            ],
        }
    ]
}


class _Guard:
    """最小守卫桩（不能用 MagicMock：`assert_current` 会被当成断言方法）。"""

    def __init__(self):
        self.snapshots = 0
        self.checked = 0

    def snapshot(self):
        self.snapshots += 1
        return object()

    def assert_current(self, ticket):
        self.checked += 1


class _Api:
    def __init__(self, result):
        self.mesh_enabled = True
        self._mesh_closed = False
        self._vin = VIN
        self._guard = _Guard()
        self.result = result
        self.calls = []

    def get_vehicle_gns(self, vin, timeout):
        self.calls.append((vin, timeout))
        return self.result


def _gateway(tmp_path, result):
    api = _Api(result)
    gw = gns.Gateway(api, tmp_path / "state.json", VIN)
    gw._load = lambda: None                      # 不读缓存文件
    gw._save = lambda data: None                 # 不落盘
    return api, gw


@pytest.mark.parametrize(
    "code", [0, 0.0, "0", "0.0", " 0 ", "0.000"]
)
def test_gns_accepts_all_zero_code_forms(tmp_path, code):
    """数字/字符串/浮点形态的成功码都要认（旧实现只认 int 0）。"""
    api, gw = _gateway(tmp_path, {"code": code, "data": DATA})
    assert gw.refresh() == ("gw.chehejia.com", 11026)
    assert gw.source == "gns"
    assert len(api.calls) == 1


@pytest.mark.parametrize(
    "result",
    [
        {"code": 100105, "data": DATA},
        {"code": "100105", "data": DATA},
        {"code": True, "data": DATA},
        {"code": "", "data": DATA},
        {"code": "N/A", "data": DATA},
        {"data": DATA},                          # 缺 code
        {"code": 0},                             # 成功码但无 data
        {"code": 0, "data": {"serviceList": []}},  # 无匹配服务
        {"code": 0, "data": {"serviceList": [
            {"serviceName": gns.SERVICE, "serviceInstanceList": [
                {"addressInfo": [{"host": "evil.example.com", "port": 11026}]},
            ]},
        ]}},
    ],
)
def test_gns_rejects_bad_code_without_raising(tmp_path, result):
    """非成功 / 缺字段 / 非法地址一律保持默认地址，不抛异常（旧行为不变）。"""
    api, gw = _gateway(tmp_path, result)
    assert gw.refresh() == gns.DEFAULT_GATEWAY
    assert gw.source == "default"
    assert len(api.calls) == 1


def test_gns_source_has_no_raw_code_compare():
    src = Path(gns.__file__).read_text(encoding="utf-8")
    assert 'type(result.get("code"))' not in src
    assert "code_is_ok(" in src


# ------------------------------------------------------------- IoT2 KMS 授权

KMS_CASES = [
    ({"code": 0, "success": True}, True),
    ({"code": "0", "success": True}, True),
    ({"code": 0.0, "success": True}, True),
    ({"code": "0.0", "success": True}, True),
    ({"code": " 0 ", "success": True}, True),
    ({"code": "0", "success": "true"}, True),
    ({"code": 0, "success": 1}, True),
    ({"code": 0, "success": "on"}, True),
    ({"code": "0", "success": "false"}, False),
    ({"code": 0, "success": "0"}, False),
    ({"code": 0, "success": 0}, False),
    ({"code": 0, "success": False}, False),
    ({"code": 0}, False),
    ({"code": 0, "success": "N/A"}, False),
    ({"code": 0, "success": ""}, False),
    ({"code": 100105, "success": True}, False),
    ({"code": "200", "success": True}, False),
    ({"success": True}, False),
    ({"code": "N/A", "success": True}, False),
    ([], False),
    ("string-body", False),
    (None, False),
]


@pytest.mark.parametrize("body,expected", KMS_CASES)
def test_kms_response_ok(body, expected):
    assert official._kms_response_ok(body) is expected


def _no_doc(func):
    """去掉 docstring 源码（注释会引用旧写法，不能靠字符串匹配误判）。"""
    body = list(func.body)
    if body and isinstance(body[0], ast.Expr) and isinstance(body[0].value, ast.Constant) \
            and isinstance(body[0].value.value, str):
        body = body[1:] or [ast.Pass()]
    func.body = body
    return ast.unparse(func)


def test_kms_source_uses_helper_only():
    tree = ast.parse(Path(official.__file__).read_text(encoding="utf-8"))
    defs = [n for n in tree.body if isinstance(n, ast.FunctionDef)]
    # 助手只允许定义一次
    assert [n.name for n in defs].count("_kms_response_ok") == 1
    src = _no_doc(next(n for n in defs if n.name == "_kms_response_ok"))
    assert 'str(body.get("code"))' not in src
    assert 'not body.get("success")' not in src
    assert "code_is_ok(" in src and "flag_state(" in src


# ------------------------------------------------------------ 签名身份派生门

def _load_key_suite():
    pkg = types.ModuleType("_lx_ks60")
    pkg.__path__ = [str(INTEG)]
    sys.modules["_lx_ks60"] = pkg
    spec = importlib.util.spec_from_file_location(
        "_lx_ks60.key_suite", INTEG / "key_suite.py")
    mod = importlib.util.module_from_spec(spec)
    sys.modules["_lx_ks60.key_suite"] = mod
    spec.loader.exec_module(mod)
    return mod


KS60 = _load_key_suite()


class _Resp:
    """urlopen 上下文管理器桩（read() 回固定 JSON）。"""

    def __init__(self, payload):
        self.raw = payload if isinstance(payload, bytes) else json.dumps(payload).encode()

    def read(self):
        return self.raw

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False


def _call_derive(monkeypatch, payload):
    """跑 derive_identity，只观察它抛出的错误（不发真网络）。"""
    monkeypatch.setattr(KS60.urllib.request, "urlopen", lambda req, timeout: _Resp(payload))
    with pytest.raises(KS60.IdentityDeriveError) as info:
        KS60.derive_identity("lixiang", "dev-xyz", "bearer-xyz")
    return str(info.value)


@pytest.mark.parametrize("code", [0, 0.0, "0", "0.0", " 0 "])
def test_key_suite_code_gate_accepts_zero_forms(monkeypatch, code):
    """成功码各形态都过门 —— 后面因缺字段才失败，说明不是被 code 判死。"""
    msg = _call_derive(monkeypatch, {"code": code, "data": {}})
    assert "code=" not in msg
    assert "缺少字段" in msg


@pytest.mark.parametrize(
    "body",
    [
        {"code": 100105, "msg": "token expired"},
        {"code": "200", "message": "rejected"},
        {"code": True},
        {"code": "N/A"},
        {},
        [1, 2, 3],
        "not-json-ok",
    ],
)
def test_key_suite_code_gate_rejects(monkeypatch, body):
    msg = _call_derive(monkeypatch, body)
    assert msg.startswith("keySuite code="), msg


@pytest.mark.parametrize("exc", [URLError("boom")])
def test_key_suite_network_errors_still_wrapped(monkeypatch, exc):
    def boom(req, timeout):
        raise exc

    monkeypatch.setattr(KS60.urllib.request, "urlopen", boom)
    with pytest.raises(KS60.IdentityDeriveError) as info:
        KS60.derive_identity("lixiang", "dev-xyz", "bearer-xyz")
    assert "keySuite" in str(info.value)


def test_key_suite_source_uses_codes_helper():
    src = (INTEG / "key_suite.py").read_text(encoding="utf-8")
    assert "from .limesh.codes import code_is_ok" in src
    assert 'j.get("code") != 0' not in src
    assert 'code_is_ok(j.get("code"), allow_missing=False)' in src
