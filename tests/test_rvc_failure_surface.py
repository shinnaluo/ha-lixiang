"""M 系（理想 ONE）send-command 通道：服务端明确失败必须报出来。

★ 2026-12-26（自检第 19 轮）

`LiApiClient._send_command_via_rvc()` 是 M 系车控的唯一出口，它把
`send_vehicle_command()` 的**返回字典**原样交给实体。而实体侧
（switch / lock / cover / fan / climate / number / select / time / fridge）
拿到返回值只记日志、**从不检查 `ok`**：

    res = await hass.async_add_executor_job(self._api.send_command, ...)
    self._optimistic_on = level != 0            # ← 直接记乐观值
    _LOGGER.info("车控 ... 已执行: %s", res)

于是服务端明确拒绝（resultCode != 0 / ok=False）时：
UI 照样显示成功、日志写「已执行」、没有任何错误提示 ——
车主看到的就是「点了没反应，但开关已经跳过去」。

对比 X 系 cmd/send 通道：`send_command` 在 resultCode 非零、
pushState=7 等分支里**直接抛 LiCommandError**，所以实体既有的
label + 乐观值回滚逻辑从未在 M 系生效。

修法（两条，都在 li_api）：
  ① `send_vehicle_command()` 返回值加 `definitive` 标志 ——
     服务端给了明确结果（同步码 / 轮询终态）为 True；
     「轮询超时、始终没终态」为 False（命令可能已生效，
     与 X 系 2026-09-23 的结论一致，不能报失败）。
  ② `_send_command_via_rvc()` 把 `ok=False 且 definitive` 翻译成
     `LiCommandError`（`submitted` = 有没有 operationId），
     超时只记 warning 并返回。
"""

from __future__ import annotations

import importlib.util
import sys
import types
from pathlib import Path

import pytest

_INTEG = Path(__file__).resolve().parent.parent / "custom_components" / "lixiang_auto"


def _install_ha_stubs() -> None:
    ha = types.ModuleType("homeassistant")
    if not hasattr(ha, "__path__"):
        ha.__path__ = []  # type: ignore[attr-defined]
    sys.modules["homeassistant"] = ha

    def _sub(name: str, **attrs):
        m = sys.modules.get(name) or types.ModuleType(name)
        for k, v in attrs.items():
            setattr(m, k, v)
        sys.modules[name] = m
        return m

    class _Base:
        def __init__(self, *a, **k):
            pass

    _sub("homeassistant.core", HomeAssistant=_Base, callback=lambda f: f)
    _sub("homeassistant.const", PERCENTAGE="%", UnitOfTemperature=types.SimpleNamespace())
    _sub("homeassistant.config_entries", ConfigEntry=_Base)
    _sub("homeassistant.exceptions", HomeAssistantError=Exception)
    for extra in ("homeassistant.helpers", "homeassistant.util", "homeassistant.util.dt"):
        _sub(extra)


def _load(name: str, path: Path):
    _install_ha_stubs()
    pkg = sys.modules.get("lixiang_auto")
    if pkg is None:
        pkg = types.ModuleType("lixiang_auto")
        pkg.__path__ = [str(_INTEG)]
        sys.modules["lixiang_auto"] = pkg
    mod_name = f"lixiang_auto.{name}"
    if mod_name in sys.modules:
        return sys.modules[mod_name]
    spec = importlib.util.spec_from_file_location(mod_name, path)
    mod = importlib.util.module_from_spec(spec)
    sys.modules[mod_name] = mod
    spec.loader.exec_module(mod)
    return mod


@pytest.fixture(scope="module")
def li_api():
    return _load("li_api", _INTEG / "li_api.py")


def _api(li_api, responder):
    """不跑真实 __init__：只给被调用路径需要的属性。"""
    api = object.__new__(li_api.LiApiClient)
    api._vin = "TESTVIN"
    # mesh_enabled 是只读 property（读 _mesh_entry.options），None 即关闭 LiMesh
    api._mesh_entry = None
    api._guard = None
    api._signed_call = responder
    api._get_mesh_token = lambda: "tok"
    return api


# ---------------------------------------------------------------- definitive 标志


def test_immediate_error_code_is_definitive(li_api):
    """同步返回错误码（没有 operationId）→ ok=False 且 definitive=True。"""
    api = _api(li_api, lambda method, path, payload, token: {
        "resultCode": "1001", "msg": "车辆不在线"})
    out = api.send_vehicle_command("remote_central_lock_lock", {}, poll=False)
    assert out["ok"] is False
    assert out["definitive"] is True, "同步错误码是明确结果，不能被当成超时吞掉"
    assert out["resultCode"] == "1001"
    assert out["operationId"] == ""


def test_immediate_empty_code_is_success(li_api):
    api = _api(li_api, lambda method, path, payload, token: {"resultCode": ""})
    out = api.send_vehicle_command("remote_central_lock_lock", {}, poll=False)
    assert out["ok"] is True
    assert out["definitive"] is True


def test_poll_explicit_failure_is_definitive(li_api, monkeypatch):
    """轮询拿到非零结果码 → 明确失败。"""
    monkeypatch.setattr(li_api, "RVC_POLL_INTERVAL", 0)
    calls = {"n": 0}

    def responder(method, path, payload, token):
        if method == "POST":
            return {"operationId": "op-1"}
        calls["n"] += 1
        return {"resultCode": "-2", "msg": "执行失败"}

    out = _api(li_api, responder).send_vehicle_command(
        "remote_central_lock_lock", {}, poll=True, timeout=0.2)
    assert out["ok"] is False
    assert out["definitive"] is True
    assert out["resultCode"] == "-2"
    assert out["operationId"] == "op-1"


def test_poll_success_is_definitive(li_api, monkeypatch):
    monkeypatch.setattr(li_api, "RVC_POLL_INTERVAL", 0)

    def responder(method, path, payload, token):
        if method == "POST":
            return {"operationId": "op-2"}
        return {"resultCode": "5", "state": "5"}

    out = _api(li_api, responder).send_vehicle_command(
        "remote_central_lock_lock", {}, poll=True, timeout=0.2)
    assert out["ok"] is True
    assert out["definitive"] is True


def test_poll_timeout_is_not_definitive(li_api, monkeypatch):
    """超时未终态：命令可能已生效 → ok=False 但 definitive=False（不报失败）。"""
    monkeypatch.setattr(li_api, "RVC_POLL_INTERVAL", 0)

    def responder(method, path, payload, token):
        if method == "POST":
            return {"operationId": "op-3"}
        return {"state": "1"}          # 一直在执行中

    out = _api(li_api, responder).send_vehicle_command(
        "remote_central_lock_lock", {}, poll=True, timeout=0.05)
    assert out["ok"] is False
    assert out["definitive"] is False
    assert "未拿到结果" in out["msg"]


# --------------------------------------------------- 通道出口把失败翻译成异常


def test_via_rvc_raises_on_definitive_failure_with_operation_id(li_api):
    def responder(method, path, payload, token):
        if method == "POST":
            return {"operationId": "op-9"}
        return {"resultCode": "-2", "msg": "set signal err!"}

    api = _api(li_api, responder)
    with pytest.raises(li_api.LiCommandError) as ei:
        api._send_command_via_rvc("remoteVehLockControl", None, poll=True, timeout=0.2)
    err = ei.value
    assert err.submitted is True, "有 operationId = 已提交到车，重试要提示核对"
    assert err.result_code == "-2"
    assert "remote_central_lock_lock" in str(err)
    assert "set signal err!" in str(err)


def test_via_rvc_raises_not_submitted_on_immediate_error(li_api):
    api = _api(li_api, lambda method, path, payload, token: {
        "resultCode": "1001", "msg": "车辆不在线"})
    with pytest.raises(li_api.LiCommandError) as ei:
        api._send_command_via_rvc("remoteVehLockControl", None, poll=False, timeout=0.2)
    assert ei.value.submitted is False, "没拿到 operationId = 未发出，可以直接重试"
    assert ei.value.result_code == "1001"


def test_via_rvc_swallows_timeout(li_api, monkeypatch, caplog):
    """轮询超时不抛错，只 warning（与 X 系 cmd/send 口径一致）。"""
    monkeypatch.setattr(li_api, "RVC_POLL_INTERVAL", 0)

    def responder(method, path, payload, token):
        if method == "POST":
            return {"operationId": "op-4"}
        return {"state": "1"}

    api = _api(li_api, responder)
    with caplog.at_level("WARNING"):
        out = api._send_command_via_rvc(
            "remoteVehLockControl", None, poll=True, timeout=0.05)
    assert out["ok"] is False
    assert out["definitive"] is False
    assert out["operationId"] == "op-4"
    assert any("未确认" in r.message or "未确认" in r.msg for r in caplog.records)


def test_via_rvc_success_returns_ok(li_api):
    api = _api(li_api, lambda method, path, payload, token: {
        "resultCode": "5", "operationId": ""})
    out = api._send_command_via_rvc("remoteVehLockControl", None, poll=False, timeout=0.2)
    assert out["ok"] is True
    assert out["definitive"] is True
    assert out["msg"] == ""


def test_via_rvc_output_shape_keeps_definitive(li_api):
    """返回字典字段集保持稳定（实体侧读 ok/msg/resultCode/operationId/raw）。"""
    api = _api(li_api, lambda method, path, payload, token: {"operationId": "op-5"})
    out = api._send_command_via_rvc("remoteVehLockControl", None, poll=False, timeout=0.2)
    assert {"ok", "definitive", "resultCode", "msg", "operationId", "raw"} <= set(out)
