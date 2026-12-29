"""多车场景下逐车隔离：单车异常不得把整个服务调用打成异常（自检第 33 轮）.

`lixiang_auto.get_sentinel_videos` / `get_file_urls` 原先在循环里直接
`await hass.async_add_executor_job(...)`，没有 per-条目 try：

    result[vin] = await hass.async_add_executor_job(api.sentinel_videos, limit)

多车账号里只要一辆车的接口抛错（超时、401、连接重置），
整个服务调用就整体异常：别的车已经查到的结果一并丢弃，
调用方（开发者工具 / 自动化）只拿到裸 traceback。
兄弟服务 `get_travel` / `get_charge` / `get_svm_photo` 早已是
「per-条目 try → result[vin] = {"error": ...}」的写法，这里补齐。

`__init__.py` 在本机无法整包 import（pyOpenSSL/libssl 环境问题），
故用 AST 取出这两个闭包，注入依赖后直接跑。
"""
from __future__ import annotations

import ast
import asyncio
import textwrap
import types
from pathlib import Path

import pytest

_INTEG = Path(__file__).resolve().parent.parent / "custom_components" / "lixiang_auto"
_DOMAIN = "lixiang_auto"


def _load_li_api():
    from .test_hmi_platform_mesh import _load_li_api as _load

    return _load()


def _extract(name: str, ns: dict):
    """取出 `_async_register_services` 里的某一个 handler 并 exec 成可调用对象."""
    src = (_INTEG / "__init__.py").read_text(encoding="utf-8")
    tree = ast.parse(src)
    node = next(n for n in ast.walk(tree)
                if isinstance(n, (ast.AsyncFunctionDef, ast.FunctionDef)) and n.name == name)
    code = textwrap.dedent(ast.get_source_segment(src, node))
    exec(compile(code, f"<{name}>", "exec"), ns)     # noqa: S102
    return ns[name]


class _ExecHass:
    """只实现这些 handler 用到的那点 hass 表面."""

    def __init__(self, entries):
        self.data = {_DOMAIN: entries}

        class _CE:
            def async_get_entry(self, eid):
                return types.SimpleNamespace(
                    data={"vin": entries[eid].get("vin") or eid})

        self.config_entries = _CE()

    async def async_add_executor_job(self, fn, *args):
        return fn(*args)


def _ns(**extra):
    ns = {
        "hass": None,
        "DOMAIN": _DOMAIN,
        "CONF_VIN": "vin",
        "_LOGGER": types.SimpleNamespace(
            error=lambda *a, **k: None, warning=lambda *a, **k: None,
            info=lambda *a, **k: None, debug=lambda *a, **k: None),
        "_service_int_arg": lambda data, key, default, **kw: (
            int(data.get(key, default)) if data.get(key) not in (None, "")
            else default),
        # ★ 第 59 轮：handler 的 code 判定改为调 li_api.response_code_ok，
        #   切片 exec 的 ns 里没有它 —— 取真实实现注入（不要复刻第二份）。
        "response_code_ok": _load_li_api().response_code_ok,
    }
    ns.update(extra)
    return ns


def _handle(name, entries, **extra):
    hass = _ExecHass(entries)
    ns = _ns(hass=hass, **extra)
    fn = _extract(name, ns)
    return fn, hass


# ---------------------------------------------------------------------------
# ① get_sentinel_videos
# ---------------------------------------------------------------------------

def _sentinel_entries(boom_vin="VIN_A"):
    def _ok(limit):
        return {"count": 1, "events": [{"eventId": "E1"}], "limit_seen": limit}

    def _boom(limit):
        raise RuntimeError("connect reset")

    return {
        "e1": {"li_api": types.SimpleNamespace(sentinel_videos=_boom), "vin": boom_vin},
        "e2": {"li_api": types.SimpleNamespace(sentinel_videos=_ok), "vin": "VIN_B"},
    }


def test_sentinel_one_vin_boom_keeps_others():
    fn, _ = _handle("_handle_get_sentinel_videos", _sentinel_entries())
    res = asyncio.run(fn(types.SimpleNamespace(data={})))
    assert res["VIN_B"]["count"] == 1, "另一辆车的真实结果必须保留"
    assert "RuntimeError" in res["VIN_A"]["error"]
    assert "connect reset" in res["VIN_A"]["error"]


def test_sentinel_single_vin_boom_is_structured_error():
    entries = {"e1": {"li_api": types.SimpleNamespace(
        sentinel_videos=lambda limit: (_ for _ in ()).throw(TimeoutError())), "vin": "VIN_A"}}
    fn, _ = _handle("_handle_get_sentinel_videos", entries)
    res = asyncio.run(fn(types.SimpleNamespace(data={})))
    assert "TimeoutError" in res["VIN_A"]["error"]


def test_sentinel_limit_passed_through():
    seen = {}

    def _api(limit):
        seen["limit"] = limit
        return {"count": 0, "events": []}

    fn, _ = _handle("_handle_get_sentinel_videos",
                    {"e1": {"li_api": types.SimpleNamespace(sentinel_videos=_api), "vin": "VIN_A"}})
    asyncio.run(fn(types.SimpleNamespace(data={"limit": "7"})))
    assert seen["limit"] == 7


def test_sentinel_target_vin_filters():
    fn, _ = _handle("_handle_get_sentinel_videos", _sentinel_entries())
    res = asyncio.run(fn(types.SimpleNamespace(data={"vin": "VIN_B"})))
    assert list(res) == ["VIN_B"]


# ---------------------------------------------------------------------------
# ② get_file_urls
# ---------------------------------------------------------------------------

def _file_entries():
    def _ok(keys):
        return {"code": 0, "data": {"urls": {k: f"https://x/{k}" for k in keys}}}

    def _boom(keys):
        raise ConnectionError("dns fail")

    def _not_dict(keys):
        return ["oops"]

    return {
        "e1": {"li_api": types.SimpleNamespace(get_svm_photo_urls=_boom), "vin": "VIN_A"},
        "e2": {"li_api": types.SimpleNamespace(get_svm_photo_urls=_ok), "vin": "VIN_B"},
        "e3": {"li_api": types.SimpleNamespace(get_svm_photo_urls=_not_dict), "vin": "VIN_C"},
    }


def test_file_urls_one_vin_boom_keeps_others():
    fn, _ = _handle("_handle_get_file_urls", _file_entries())
    res = asyncio.run(fn(types.SimpleNamespace(data={"file_keys": ["a.jpg"]})))
    assert res["VIN_B"]["urls"] == {"a.jpg": "https://x/a.jpg"}
    assert "ConnectionError" in res["VIN_A"]["error"]


def test_file_urls_non_dict_payload_is_error_not_crash():
    fn, _ = _handle("_handle_get_file_urls", _file_entries())
    res = asyncio.run(fn(types.SimpleNamespace(data={"file_keys": ["a.jpg", "b.jpg"]})))
    assert "TypeError" in res["VIN_C"]["error"]
    assert "VIN_B" in res


def test_file_urls_business_code_error_path_still_works():
    def _coded(keys):
        return {"code": 100035, "message": "服务不可用"}

    fn, _ = _handle("_handle_get_file_urls", {"e1": {
        "li_api": types.SimpleNamespace(get_svm_photo_urls=_coded), "vin": "VIN_A"}})
    res = asyncio.run(fn(types.SimpleNamespace(data={"file_keys": ["a.jpg"]})))
    assert res["VIN_A"]["error"].startswith("code=100035")


def test_file_urls_comma_string_keys():
    fn, _ = _handle("_handle_get_file_urls", _file_entries())
    res = asyncio.run(fn(types.SimpleNamespace(data={"file_keys": "a.jpg, b.jpg"})))
    assert set(res["VIN_B"]["urls"]) == {"a.jpg", "b.jpg"}


def test_file_urls_empty_keys_short_circuits():
    fn, _ = _handle("_handle_get_file_urls", _file_entries())
    res = asyncio.run(fn(types.SimpleNamespace(data={})))
    assert res == {"error": "file_keys 不能为空"}


# ---------------------------------------------------------------------------
# ③ 源码守卫：两个 handler 的循环体必须自带 try
# ---------------------------------------------------------------------------

@pytest.mark.parametrize("name,exec_call", [
    ("_handle_get_sentinel_videos", "sentinel_videos"),
    ("_handle_get_file_urls", "get_svm_photo_urls"),
])
def test_handler_loop_has_per_entry_try(name, exec_call):
    src = (_INTEG / "__init__.py").read_text(encoding="utf-8")
    tree = ast.parse(src)
    node = next(n for n in ast.walk(tree)
                if isinstance(n, ast.AsyncFunctionDef) and n.name == name)
    loops = [n for n in ast.walk(node) if isinstance(n, ast.For)]
    assert loops, f"{name} 应有遍历条目的 for"
    body = [n for n in ast.walk(loops[0]) if isinstance(n, ast.Try)]
    assert body, f"{name} 的条目循环里必须有 try，否则单车异常连坐整个服务"
    handlers = " ".join(ast.dump(h) for n in body for h in n.handlers)
    assert "Exception" in handlers, "必须捕获 Exception（接口层什么都可能抛）"
