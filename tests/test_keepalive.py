# -*- coding: utf-8 -*-
"""连接复用（keep-alive）传输层的行为契约（1.8.0）。

为什么单独测这个：它是**性能优化**，改错不会报错、只会变慢或行为漂移。
所以把「复用 / 关闭后重建 / 400 语义 / 失败兜底」钉成用例。

不依赖 HA 运行时：li_api 里的 homeassistant 用最小桩顶替（与 tests/conftest.py
的「按文件路径加载」思路一致）。
"""
from __future__ import annotations

import importlib.util
import os
import sys
import types
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
MOD_PATH = ROOT / "custom_components" / "lixiang_auto" / "li_api.py"


def _make_ha_module(name: str) -> None:
    """造一个「要什么给什么」的 homeassistant 子模块桩。

    属性访问一律返回一个空类（`from homeassistant.x import Y` 能拿到类），
    这样不必逐个补 stub，也不会因为上游多 import 一个名字就跳过用例。
    """
    if name in sys.modules:
        return
    made = {}

    def _auto(_name):
        if _name.startswith("__"):
            raise AttributeError(_name)
        if _name not in made:
            # ★ 异常类必须是真异常：LiApiError(HomeAssistantError) 要能被
            #   pytest.raises / except 捕获，否则桩就把行为测歪了。
            base = (Exception,) if _name.endswith(
                ("Error", "Exception", "Failed")) else (object,)
            made[_name] = type(_name, base, {})
        return made[_name]

    m = types.ModuleType(name)
    m.__path__ = []
    m.__getattr__ = _auto
    sys.modules[name] = m
    parent, _, child = name.rpartition(".")
    if parent:
        _make_ha_module(parent)
        setattr(sys.modules[parent], child, m)


def _make_pkg(name: str, path: Path) -> None:
    """造一个只有 __path__ 的包壳，让 `.const` 这类相对 import 能找到文件。

    ★ 必须覆盖写入：别的用例可能已经把同名条目放进 sys.modules（那是个不带
      __path__ 的裸模块），复用会让 .const 找不到父包。
    """
    m = types.ModuleType(name)
    m.__path__ = [str(path)]
    sys.modules[name] = m
    parent, _, child = name.rpartition(".")
    if parent:
        setattr(sys.modules[parent], child, m)


@pytest.fixture(scope="module")
def li():
    _make_ha_module("homeassistant")
    # 只加载 li_api 这一个模块：不执行包的 __init__（它依赖 HA 运行时的枚举）
    _make_pkg("custom_components", ROOT / "custom_components")
    _make_pkg("custom_components.lixiang_auto", MOD_PATH.parent)
    name = "custom_components.lixiang_auto.li_api"
    spec = importlib.util.spec_from_file_location(name, MOD_PATH)
    mod = importlib.util.module_from_spec(spec)
    sys.modules[name] = mod

    # ★ 关键：tests/conftest.py 把集成目录塞进了 sys.path，而集成里有 select.py，
    #   会被 stdlib 的 `import select`（http.client → socket → selectors）命中，
    #   于是撞成「tried relative import with no known parent package」。
    #   加载期间临时把该目录挪出 sys.path，加载完恢复。
    integ_dir = str(MOD_PATH.parent)
    saved_path = list(sys.path)
    sys.path[:] = [p for p in sys.path
                   if os.path.normcase(os.path.abspath(p or "."))
                   != os.path.normcase(os.path.abspath(integ_dir))]
    try:
        # li_api 会顺带 import 一串 HA 名字；缺哪个就补哪个（最多 40 次）
        for _ in range(40):
            try:
                spec.loader.exec_module(mod)
                return mod
            except ModuleNotFoundError as err:
                if not (err.name or "").startswith("homeassistant"):
                    pytest.skip(f"li_api 依赖缺失，跳过: {err}")
                _make_ha_module(err.name)
            except Exception as err:  # noqa: BLE001 —— 依赖不全就跳过
                pytest.skip(f"li_api 依赖缺失，跳过: {err}")
    finally:
        sys.path[:] = saved_path
    pytest.skip("li_api 依赖补桩失败，跳过")


class _Resp:
    def __init__(self, status=200, body=b'{"ok": true}', will_close=False):
        self.status = status
        self._body = body
        self.will_close = will_close

    def read(self):
        return self._body


class _Conn:
    """记录被复用次数的假连接。"""

    def __init__(self, resp=None, exc=None):
        self.resp = resp or _Resp()
        self.exc = exc
        self.sent = 0
        self.closed = False

    def request(self, method, path, body=None, headers=None):
        self.sent += 1
        if self.exc is not None:
            raise self.exc

    def getresponse(self):
        return self.resp

    def close(self):
        self.closed = True


def _patch(monkeypatch, li, conn):
    made = []

    def _fake_conn(timeout=20):
        made.append(conn)
        return conn

    monkeypatch.setattr(li, "_ka_conn", _fake_conn)
    # 让 _ka_drop() 能真的关到这条假连接（真实实现里它关的是线程局部那条）
    monkeypatch.setattr(li._KA, "conn", conn, raising=False)
    return made


def test_同一条连接被复用(li, monkeypatch):
    """这条必须走【真的】_ka_conn，才能验证线程局部缓存，别把桩也测了。"""
    built = []

    def _fake_ctor(host, timeout=20, context=None):
        c = _Conn()
        built.append(c)
        return c

    li._ka_drop()
    monkeypatch.setattr(li.http.client, "HTTPSConnection", _fake_ctor)

    assert li._http_json_ka("GET", "/p", {}, None) == {"ok": True}
    assert li._http_json_ka("GET", "/p", {}, None) == {"ok": True}

    assert len(built) == 1, "两次调用应只建一次连接"
    assert built[0].sent == 2, "第二次应复用同一条连接"


def test_服务端要求关闭时丢弃连接(li, monkeypatch):
    first = _Conn(_Resp(will_close=True))
    made = _patch(monkeypatch, li, first)
    li._http_json_ka("GET", "/p", {}, None)
    assert first.closed is True
    assert getattr(li._KA, "conn", None) is None, "will_close 后应丢弃连接"


def test_HTTP_400_仍抛_LiApiError_且带状态码(li, monkeypatch):
    conn = _Conn(_Resp(status=400, body=b'{"message":"invalid_path"}'))
    _patch(monkeypatch, li, conn)

    with pytest.raises(li.LiApiError) as ei:
        li._http_json_ka("POST", "/p", {}, b"{}")
    # get_vss_state 靠 "400" / "invalid_path" 字符串判断坏路径，必须保留
    assert "400" in str(ei.value)
    assert "invalid_path" in str(ei.value)


def test_连接层异常退回_urllib(li, monkeypatch):
    conn = _Conn(exc=ConnectionResetError("boom"))
    _patch(monkeypatch, li, conn)
    calls = []

    def _fallback(method, path, headers, body):
        calls.append(path)
        return {"fallback": True}

    monkeypatch.setattr(li, "_http_json_urllib", _fallback)

    assert li._http_json_ka("POST", "/p", {}, b"{}") == {"fallback": True}
    assert calls == ["/p"], "连接层失败应退回 urllib 一次"
    assert conn.closed is True, "出错后必须丢弃坏连接"


def test_非_JSON_响应给出清晰错误(li, monkeypatch):
    conn = _Conn(_Resp(body=b"<html>502</html>"))
    _patch(monkeypatch, li, conn)

    with pytest.raises(li.LiApiError) as ei:
        li._http_json_ka("GET", "/p", {}, None)
    assert "不是 JSON" in str(ei.value)


# ── 1.8.2：只读白名单（合上游 1.7.3）─────────────────────────────────
# 白名单判断错的方向只有两种：把有副作用的写请求放进来（危险，可能重发车控），
# 或把只读请求漏在外（只是慢）。两个方向都要钉。


def test_白名单包含车控结果轮询(li):
    assert li._ka_readonly("GET", li.EP_CMD_RESULT + "/abc123") is True


def test_白名单包含任务大师列表与字典(li):
    assert li._ka_readonly("GET", li.EP_TASK_LIST.format(vin="V")) is True
    assert li._ka_readonly("GET", li.EP_TASK_DICT.format(vin="V")) is True


def test_白名单绝不放进写请求(li):
    """车控 / 任务保存 / 预约这类有副作用的请求，一条都不能复用重发。"""
    for path in (li.EP_CMD_SEND, li.EP_TASK_SAVE.format(vin="V"),
                 li.EP_TASK_UPDATE.format(vin="V"),
                 li.EP_TASK_DELETE.format(vin="V", config_id="1"),
                 li.EP_RVC_SEND, li.EP_WAKEUP):
        assert li._ka_readonly("POST", path) is False, path


def test_白名单_VSS批读允许_POST(li):
    """VSS 批读是幂等读，虽是 POST 也复用（这里是最热的路径）。"""
    assert li._ka_readonly(
        "POST", "/ssp-cloud-vss-service/mobile/vss/get-batch") is True


def test_白名单只放_GET_且前缀要对(li):
    # v3-0/vehicles 下的只读 GET 放行
    assert li._ka_readonly(
        "GET", "/ssp-as-mobile-api/v3-0/vehicles/V/real-time-state") is True
    # 同域的写接口（v1-0 的 *-update）既不在白名单前缀里，方法也不是 GET
    assert li._ka_readonly(
        "POST", "/ssp-as-mobile-api/v1-0/vehicles/charge-threshold-update") is False
    assert li._ka_readonly("GET", "/unknown/path") is False


def test_任务通道也吃白名单(li, monkeypatch):
    """_signed_call_task 原来直连 urllib，任务列表 GET 也应走复用。"""
    hit = []

    def _ka(method, path, headers, body):
        hit.append((method, path))
        return {"ka": True}

    def _no_urllib(*_a, **_k):
        raise AssertionError("白名单命中时不该再走 urllib")

    monkeypatch.setattr(li, "_http_json_ka", _ka)
    monkeypatch.setattr(li.urllib.request, "urlopen", _no_urllib)
    api = li.LiApiClient.__new__(li.LiApiClient)
    api._vin = "V"
    api._key_id = "k"
    api._xdev = "d"
    api._app_token = "t"
    api._hac = b"secret"
    path = li.EP_TASK_LIST.format(vin="V")
    assert api._signed_call_task("GET", path, "", "bearer") == {"ka": True}
    assert hit == [("GET", path)]
