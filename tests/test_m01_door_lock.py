"""M 系（理想ONE）四门锁状态方向 —— `Semantics.LOCKED` 约定 0 = 已落锁。

背景（自检第 21 轮）：
`map_realtime_state` 里主驾门锁早就做了取反（`1 - isLock`），但
副驾 / 左后 / 右后门锁是 `_int01(isLock)` **直接写入** ⇒ 同一份响应里，
`lock_main` 报「已落锁」而另外三个门锁报「未落锁」（binary_sensor 的
`is_on` 对 LOCKED 是 `0 → on=未落锁`）。四门锁方向必须同源。
"""

from __future__ import annotations

import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
CC = ROOT / "custom_components" / "lixiang_auto"
if str(CC) not in sys.path:
    sys.path.insert(0, str(CC))

import m01_state  # noqa: E402  （按文件导入，绕开包 __init__ 的 HA 依赖）


LOCK_KEYS = ("lock_main", "lock_copilot", "lock_back_left", "lock_back_right")

_ALL_DOORS = {
    "mainDoor": "mainDoor",
    "copilotDoor": "copilotDoor",
    "backLeftDoor": "backLeftDoor",
    "backRightDoor": "backRightDoor",
}


def _map(doors: dict) -> dict:
    return m01_state.map_realtime_state({"doorSwitchStatus": doors})


def _all(raw):
    return {field: {"isLock": raw} for field in _ALL_DOORS}


@pytest.mark.parametrize("raw", ["1", 1, "true", True])
def test_locked_doors_report_zero_everywhere(raw):
    """isLock 表示「是否落锁」，实测休眠车（必然落锁）报 1 → 四门锁都写 0。"""
    out = _map(_all(raw))
    for key in LOCK_KEYS:
        assert out[key]["value"] == 0, f"{key} 已落锁却写成 {out[key]['value']}"


@pytest.mark.parametrize("raw", ["0", 0, "false", False])
def test_unlocked_doors_report_one_everywhere(raw):
    out = _map(_all(raw))
    for key in LOCK_KEYS:
        assert out[key]["value"] == 1, f"{key} 未落锁却写成 {out[key]['value']}"


def test_missing_is_lock_is_not_written():
    """字段缺失 → 不写该键（别把 unknown 写成「未落锁」）。"""
    out = _map({
        "mainDoor": {"isOpen": "0"},
        "copilotDoor": {"isOpen": "0"},
        "backLeftDoor": {"isOpen": "0"},
        "backRightDoor": {"isOpen": "0"},
    })
    for key in LOCK_KEYS:
        assert key not in out, f"{key} 无 isLock 却写入了 {out.get(key)}"


def test_none_lock_does_not_overwrite():
    out = _map({"copilotDoor": {"isLock": None}, "mainDoor": {"isLock": "1"}})
    assert "lock_copilot" not in out
    assert out["lock_main"]["value"] == 0


def test_lock_helper_matches_lock_py_semantics():
    """`_locked()` 与 `lock.py` 的 `int(value) == 0 → locked` 同向。"""
    assert m01_state._locked("1") == 0      # 已落锁
    assert m01_state._locked(1) == 0
    assert m01_state._locked("0") == 1      # 未落锁
    assert m01_state._locked(0) == 1
    assert m01_state._locked(None) is None
    assert m01_state._locked("未知") is None


def test_partial_response_keeps_direction_consistent():
    """只回部分门时，回了的门仍按同一方向写。"""
    out = _map({
        "mainDoor": {"isLock": "1"},
        "backLeftDoor": {"isLock": "0"},
    })
    assert out["lock_main"]["value"] == 0
    assert out["lock_back_left"]["value"] == 1
    assert "lock_copilot" not in out
    assert "lock_back_right" not in out
