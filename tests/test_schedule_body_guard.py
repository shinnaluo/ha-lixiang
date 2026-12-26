"""X 系「预约充电」开关（HTTP 通道）不许用硬编码假值覆盖车主的预约时刻表。

★ 2026-12-26（自检第 5 轮）
  接上一轮（M 系 `set_charge_appointment` 的 `or "00:00"`），同类问题的第二处：
  `switch.py` 的 `__SCHEDULED__` 分支（X 系 HTTP 通道）此前是

      "OrderChargingMode":      _raw("charge_order_mode", "2"),
      "reserveStartTime":       _raw("scheduled_charge_start", "23:00"),
      "NewReserveFinishTime":   _raw("scheduled_charge_end",   "08:00"),
      "isContinue": "0",

  即车况里缺这些信号时，点一下开关就把 `23:00–08:00 / 低价充电 / 不连续`
  写进服务端 —— 车主自己的预约被覆盖，界面却显示成功。而 LiMesh 通道
  （`mesh_settings.command()`）早就守卫「预约充电配置不完整，未发送」。

  修法：把「校验 + body 生成」抽成 `mesh_settings.schedule_body()`，
  两条通道共用；HTTP 分支不再有默认值。
"""
from __future__ import annotations

import json
import sys
from importlib import import_module
from pathlib import Path
from types import ModuleType, SimpleNamespace

import pytest

_INTEG = Path(__file__).resolve().parent.parent / "custom_components" / "lixiang_auto"
_SWITCH = (_INTEG / "switch.py").read_text(encoding="utf-8")


@pytest.fixture(scope="module")
def ms():
    pkg = ModuleType("fake_sched")
    pkg.__path__ = [str(_INTEG)]
    sys.modules[pkg.__name__] = pkg
    sys.modules["homeassistant.exceptions"] = SimpleNamespace(
        HomeAssistantError=RuntimeError
    )
    return import_module("fake_sched.mesh_settings")


def _state(ms, start="23:00", end="07:00", mode="2", switch="1"):
    return {ms.START: start, ms.END: end, ms.MODE: mode, ms.SWITCH: switch}


def test_full_state_builds_body_without_defaults(ms):
    body = ms.schedule_body(ms.SWITCH, "1", _state(ms))
    assert body["controlType"] == "3"
    assert body["statusControlRequest"] == 255
    assert body["OrderChargingSwitch"] == "1"
    assert body["OrderChargingMode"] == "2"
    assert body["reserveStartTime"] == "23:00"
    assert body["NewReserveFinishTime"] == "07:00"
    assert body["isContinue"] == 0


def test_target_overrides_switch_but_keeps_schedule(ms):
    body = ms.schedule_body(ms.SWITCH, "0", _state(ms, switch="1"))
    assert body["OrderChargingSwitch"] == "0"
    assert body["reserveStartTime"] == "23:00" and body["NewReserveFinishTime"] == "07:00"


@pytest.mark.parametrize(
    "kwargs",
    [
        {"start": None},
        {"end": None},
        {"mode": None},
        {"mode": "7"},
    ],
)
def test_incomplete_state_refuses(ms, kwargs):
    with pytest.raises(RuntimeError):
        ms.schedule_body(ms.SWITCH, "1", _state(ms, **kwargs))


def test_command_and_http_share_same_body(ms):
    """两条通道对同一 state 必须生成同一套 core 字段（防再次漂移）。"""
    state = _state(ms)
    _, data = ms.command(ms.SWITCH, "1", state, {})
    core = {k: data[k] for k in (
        "statusControlRequest", "controlType", "OrderChargingSwitch",
        "OrderChargingMode", "reserveStartTime", "NewReserveFinishTime", "isContinue")}
    assert core == ms.schedule_body(ms.SWITCH, "1", state)


def test_switch_http_path_has_no_hardcoded_defaults():
    """源码守护：X 系 HTTP 分支必须走 schedule_body，不许再出现 23:00/08:00/"2" 兜底。"""
    send = _SWITCH.find("async def _send(self, level: int)")
    assert send > 0
    i = _SWITCH.find('if self._control_type == "__SCHEDULED__":', send)
    j = _SWITCH.find("elif self._control_type == \"__INSULATION__\":", i)
    assert i > 0 and j > i
    block = _SWITCH[i:j]
    assert "cmd_data = schedule_body(" in block, "HTTP 分支必须复用共享校验"
    for bad in ('"23:00"', '"08:00"', '"OrderChargingMode": _raw'):
        assert bad not in block, f"仍有硬编码兜底：{bad}"

def test_channel_check_precedes_config_check():
    """先校验通道、再校验配置：否则「未启用 LiMesh」会被误报成「配置不完整」。"""
    send = _SWITCH.find("async def _send(self, level: int)")
    i = _SWITCH.find('if self._control_type == "__SCHEDULED__":', send)
    j = _SWITCH.find('elif self._control_type == "__INSULATION__":', i)
    block = _SWITCH[i:j]
    a = block.find('ensure_job_channel_supported("remote_charge_control")')
    b = block.find("cmd_data = schedule_body(")
    assert a > 0 and b > 0 and a < b
