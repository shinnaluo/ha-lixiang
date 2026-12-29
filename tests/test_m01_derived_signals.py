"""M 系（理想ONE/M01）派生信号：别名/派生必须在 real-time-state 分支也补。

背景
----
`_async_update_data` 有两条数据路径：

① 正常 VSS 成功路径 —— 从 `VSS_PATHS` 组装 `data["vss"]`，然后补
   虚拟别名信号（`alias_signal`）与派生信号（`compute`）。
② M 系（理想ONE/M01）分支 —— `vss:get-batch` 对该车型恒返 503
   （`access_denied` / HTTP 503），正常路径走不到，数据全来自
   `except` 里 `real-time-state` 的映射 `map_realtime_state()`。

自检第 50 轮发现：②只做了 `data["vss"] = dict(mapped)`，**没补别名/派生**。
后果（这些是 `universal=True` 的实体，所有车型都建）：
  · `range_total_cltc` / `range_total_wltc`（总续航）永久 unknown ——
    ONE 的 real-time-state 里 `range_elec_cltc`（batteryEndurance）与
    `range_fuel_cltc`（fuelEndurance）都有，只是没人加起来；
  · `charge_power`（充电功率 = AC 电压 × 电流 / 1000）永久 unknown ——
    ONE 的 `charge_voltage_ac`（voltage）/ `charge_current_ac`（current）都有。
也就是说「增程车的总续航」与「充电功率」这两个最直观的实体在 ONE 上是死的。

另外别名 `door_front_trunk`（← `lock_front_trunk`）同样只在①补齐。

本模块锁定：两条路径共用同一个实现 `_apply_derived_signals()`，且函数
行为保持一致（补别名、补派生、不覆盖已有键、空输入不炸）。
"""
from __future__ import annotations

import ast
from pathlib import Path

import pytest

from .test_owner_cache_negative import _load_coordinator

_INTEG = Path(__file__).resolve().parent.parent / "custom_components" / "lixiang_auto"


# ---------------------------------------------------------------- 基础行为
def _mod():
    return _load_coordinator()


def test_range_total_from_m01_forms():
    """CLTC 总续航 = 纯电 + 燃油（ONE 的 real-time-state 形态）。"""
    mod = _mod()
    vss = {
        "range_elec_cltc": {"value": 500.0, "ts": "2026-12-27 00:00:00"},
        "range_fuel_cltc": {"value": 300.0, "ts": "2026-12-27 00:00:00"},
    }
    mod._apply_derived_signals(vss)
    assert vss["range_total_cltc"]["value"] == pytest.approx(800.0)
    assert vss["range_total_cltc"]["computed"] is True


def test_range_total_partial_forms():
    """只有一个续航时按 0 补（纯电车型没有燃油续航）。"""
    mod = _mod()
    only_elec = {"range_elec_cltc": {"value": 610}}
    mod._apply_derived_signals(only_elec)
    assert only_elec["range_total_cltc"]["value"] == pytest.approx(610.0)

    only_fuel = {"range_fuel_cltc": {"value": 45}}
    mod._apply_derived_signals(only_fuel)
    assert only_fuel["range_total_cltc"]["value"] == pytest.approx(45.0)


def test_range_total_none_when_no_input():
    """两个输入都没有 → 值为 None（实体 unknown，不是 0）。"""
    mod = _mod()
    vss = {}
    mod._apply_derived_signals(vss)
    assert vss["range_total_cltc"]["value"] is None


def test_charge_power_from_m01_forms():
    """充电功率 = AC 电压 × 电流 / 1000（ONE 实测 377V×0A=0，219V×30A=6.57）。"""
    mod = _mod()
    vss = {
        "charge_voltage_ac": {"value": 219.0},
        "charge_current_ac": {"value": 30.0},
    }
    mod._apply_derived_signals(vss)
    assert vss["charge_power"]["value"] == pytest.approx(6.57)

    idle = {"charge_voltage_ac": {"value": 377.0}, "charge_current_ac": {"value": 0.0}}
    mod._apply_derived_signals(idle)
    assert idle["charge_power"]["value"] == pytest.approx(0.0)


def test_alias_copied():
    """别名信号：door_front_trunk ← lock_front_trunk。"""
    mod = _mod()
    vss = {"lock_front_trunk": {"value": 1, "ts": "x"}}
    mod._apply_derived_signals(vss)
    assert vss["door_front_trunk"] == {"value": 1, "ts": "x"}


def test_alias_not_invented():
    """源键不存在时不凭空造别名键（否则实体凭空出现）。"""
    mod = _mod()
    vss = {"range_elec_cltc": {"value": 1}}
    mod._apply_derived_signals(vss)
    assert "door_front_trunk" not in vss


def test_existing_key_not_overwritten():
    """VSS 自己报了同名键时不得被派生值覆盖。"""
    mod = _mod()
    vss = {
        "range_elec_cltc": {"value": 100},
        "range_fuel_cltc": {"value": 100},
        "range_total_cltc": {"value": 999, "ts": "服务端真值"},
        "charge_power": {"value": 1.23},
    }
    mod._apply_derived_signals(vss)
    assert vss["range_total_cltc"]["value"] == 999
    assert vss["charge_power"]["value"] == 1.23


def test_compute_failure_is_swallowed(monkeypatch):
    """派生函数抛错时只记 debug，不影响其它键（不能拖垮整帧）。"""
    mod = _mod()
    calls = []

    def _boom(vss):
        calls.append(1)
        raise RuntimeError("boom")

    monkeypatch.setitem(mod._COMPUTE_FNS, "lambda vss: _boom(vss)", _boom)
    monkeypatch.setattr(
        mod, "_SIGNALS",
        {"bad": type("S", (), {"alias_signal": None,
                               "compute": "lambda vss: _boom(vss)"})()},
    )
    vss: dict = {}
    mod._apply_derived_signals(vss)       # 不得抛出
    assert calls and "bad" not in vss


def test_does_not_mutate_nothing_on_weird_spec(monkeypatch):
    """静态表里出现 None spec（异常形态）时不炸。"""
    mod = _mod()
    monkeypatch.setattr(mod, "_SIGNALS", {"x": None})
    vss: dict = {}
    mod._apply_derived_signals(vss)
    assert vss == {}


# ------------------------------------------------------- M 系 payload 端到端
def _m01_payload() -> dict:
    """理想ONE real-time-state 的最小形态（结构照 m01_state 注释里的实测）。"""
    return {
        "timestamp": "2026-12-27 00:00:00",
        "chargeSetting": {
            "enduranceStatus": {
                "residueBattery": 62,
                "batteryEndurance": 500,
                "fuelEndurance": 300,
            },
            "chargeStatus": {"chargeStatus": 10, "voltage": 377.0, "current": 0.0},
        },
    }


def test_m01_payload_gains_derived_signals():
    """映射出来的信号字典补上派生值后才给实体用。"""
    mod = _mod()
    from lixiang_auto.m01_state import map_realtime_state

    mapped = map_realtime_state(_m01_payload())
    assert "range_total_cltc" not in mapped      # 映射层不负责派生
    mod._apply_derived_signals(mapped)
    assert mapped["range_total_cltc"]["value"] == pytest.approx(800.0)
    assert mapped["charge_power"]["value"] == pytest.approx(0.0)
    # 其它映射值原样保留
    assert mapped["battery_level"]["value"] == 62


# ------------------------------------------------------------- 源码守卫
def _method(name: str) -> ast.AsyncFunctionDef:
    tree = ast.parse((_INTEG / "coordinator.py").read_text(encoding="utf-8"))
    for node in ast.walk(tree):
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) and node.name == name:
            return node
    raise AssertionError(f"找不到方法 {name}")


def _called_names(node: ast.AST) -> list[str]:
    out: list[str] = []
    for sub in ast.walk(node):
        if isinstance(sub, ast.Call):
            fn = sub.func
            if isinstance(fn, ast.Name):
                out.append(fn.id)
            elif isinstance(fn, ast.Attribute):
                out.append(fn.attr)
    return out


def test_update_data_calls_derived_twice():
    """两个数据路径都必须补别名/派生（少一处就是本轮的 bug 回潮）。"""
    calls = _called_names(_method("_async_update_data"))
    assert calls.count("_apply_derived_signals") == 2


def test_update_data_has_no_inline_compute_loop():
    """别名/派生循环只允许存在于 `_apply_derived_signals` 里（单一实现）。"""
    body = ast.unparse(_method("_async_update_data"))
    assert "alias_signal" not in body
    assert "compute" not in body.replace("computed", "")


def test_helper_is_module_level():
    """助手必须是模块级函数（两条路径共用，不是某个类的私有方法）。"""
    tree = ast.parse((_INTEG / "coordinator.py").read_text(encoding="utf-8"))
    top = [n.name for n in tree.body if isinstance(n, ast.FunctionDef)]
    assert "_apply_derived_signals" in top
