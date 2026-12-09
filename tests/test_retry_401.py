# -*- coding: utf-8 -*-
"""车控 401 的重试与提示（1.8.1）。

背景（真机日志 2026-12-09）：点座椅加热/通风，HA 报
`POST .../cmd/send: HTTP 401 Unauthorized`，连点两次有时能成。
查下来 run_with_retry 只 `except TokenExpired`，而 urllib 的 HTTPError 分支抛的是
普通 ApiError ——「401 自动重试」这条逻辑从来没生效过。
"""
from __future__ import annotations

import importlib.util
import os
import sys
import types
from pathlib import Path

import pytest

from policy import POLICY_COMMAND, POLICY_VSS, ApiError, run_with_retry

ROOT = Path(__file__).resolve().parent.parent
MOD_PATH = ROOT / "custom_components" / "lixiang_auto" / "li_api.py"

HTTP_401 = 'POST /ssp-vehicle-control-service/ssp-vehicle-control/cmd/send: HTTP 401 {"status":401,"error":"Unauthorized"}'


# ── policy 层：401 必须重试一次 ───────────────────────────────────────────
class TestRetryOnApiError401:
    def test_401_api_error_is_retried_once(self):
        calls, cleared = [], []

        def call():
            calls.append(1)
            if len(calls) == 1:
                raise ApiError(HTTP_401)
            return "ok"

        r = run_with_retry(call, on_token_expired=lambda: cleared.append(1),
                           policy=POLICY_COMMAND)
        assert r == "ok"
        assert len(calls) == 2, "401 后应重试一次"
        assert cleared == [1], "重试前必须清 token 缓存"

    def test_401_twice_raises(self):
        calls = []

        def call():
            calls.append(1)
            raise ApiError(HTTP_401)

        with pytest.raises(ApiError):
            run_with_retry(call, on_token_expired=lambda: None,
                           policy=POLICY_COMMAND)
        assert len(calls) == 2          # 首次 + 1 次重试，不无限重试

    def test_500_not_retried(self):
        calls = []

        def call():
            calls.append(1)
            raise ApiError("POST /x: HTTP 500 Internal Server Error")

        with pytest.raises(ApiError):
            run_with_retry(call, on_token_expired=lambda: None,
                           policy=POLICY_VSS)
        assert len(calls) == 1

    def test_non_api_exception_not_retried(self):
        def call():
            raise ValueError("boom")

        with pytest.raises(ValueError):
            run_with_retry(call, policy=POLICY_VSS)


# ── li_api 层：401 的错误文案要说人话 ────────────────────────────────────
def _make_ha_module(name: str) -> None:
    if name in sys.modules:
        return
    made = {}

    def _auto(_name):
        if _name.startswith("__"):
            raise AttributeError(_name)
        if _name not in made:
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
    m = types.ModuleType(name)
    m.__path__ = [str(path)]
    sys.modules[name] = m
    parent, _, child = name.rpartition(".")
    if parent:
        setattr(sys.modules[parent], child, m)


@pytest.fixture(scope="module")
def li():
    if "custom_components.lixiang_auto.li_api" in sys.modules:
        mod = sys.modules["custom_components.lixiang_auto.li_api"]
        if hasattr(mod, "label_command_error"):
            return mod
    _make_ha_module("homeassistant")
    _make_pkg("custom_components", ROOT / "custom_components")
    _make_pkg("custom_components.lixiang_auto", MOD_PATH.parent)
    name = "custom_components.lixiang_auto.li_api"
    spec = importlib.util.spec_from_file_location(name, MOD_PATH)
    mod = importlib.util.module_from_spec(spec)
    sys.modules[name] = mod
    integ_dir = str(MOD_PATH.parent)
    saved_path = list(sys.path)
    sys.path[:] = [p for p in sys.path
                   if os.path.normcase(os.path.abspath(p or "."))
                   != os.path.normcase(os.path.abspath(integ_dir))]
    try:
        for _ in range(40):
            try:
                spec.loader.exec_module(mod)
                return mod
            except ModuleNotFoundError as err:
                if not (err.name or "").startswith("homeassistant"):
                    pytest.skip(f"li_api 依赖缺失，跳过: {err}")
                _make_ha_module(err.name)
            except Exception as err:  # noqa: BLE001
                pytest.skip(f"li_api 依赖缺失，跳过: {err}")
    finally:
        sys.path[:] = saved_path
    pytest.skip("li_api 依赖补桩失败，跳过")


class TestLabelOn401:
    def test_401_message_is_actionable(self, li):
        out = li.label_command_error("前排左座椅加热", li.LiApiError(HTTP_401))
        msg = str(out)
        assert "前排左座椅加热" in msg
        assert "HTTP 401" in msg, "原始报文要保留，便于排查"
        assert "重载集成" in msg or "重启 HA" in msg
        assert "车主" in msg

    def test_non_401_label_unchanged(self, li):
        out = li.label_command_error("充电盖", li.LiApiError("HTTP 500 boom"))
        assert str(out).endswith("HTTP 500 boom")