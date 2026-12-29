"""M 系（理想ONE/M01）空帧不该把整帧清空（自检第 52 轮）。

## 背景

`_async_update_data` 里 M 系的实时数据只能从 `except` 分支进（`vss:get-batch`
对 ONE 恒返 503）。那条分支原来写：

```python
data["vss"] = dict(_mapped_m or {})
```

映射为空有三种常见来源：real-time-state 接口临时失败（`_realtime_state_signals`
异常时返回 `{}`）、车睡着/地下车库没信号、服务端偶发空报文 —— 三者都落到
同一个 `_mapped_m` 为空上。空了就写 `{}`，后果是：

* `_apply_derived_signals({})` 只补出几个 `value=None` 的派生键，
  ONE 上**所有**实体在这一轮里一起变 unknown（记录器/logbook 全是空值抖动，
  曲线还被切断）；
* 与第 51 轮刚定的「空映射不推进 `vss_polled_at`」自相矛盾 —— 时间戳明说
  这是上一帧，数据却是空的；
* 同一个函数里的离线分支（`prev = (self.data or {}).get("vss")`）一直是保留
  上一帧的，两条「本轮没有新数据」的路径口径不一致。

修法：空映射沿用上一帧（`_prev_m`），并写 `vss_skipped` 说明原因（该字段
只在 diagnostics 里透出，第 51 轮已核）；**非空时仍然只铺本次映射的键**，
不把上一帧里本次没提到的信号续命 —— 端上真把某信号摘掉时要能正常消失。
"""

from __future__ import annotations

import ast
from pathlib import Path

import pytest

from .test_vss_polled_stamp import _api, _drive_m01, _method, _mod

COORD = (Path(__file__).resolve().parent.parent
         / "custom_components" / "lixiang_auto" / "coordinator.py")


# --------------------------------------------------------------- 行为用例
def test_empty_mapping_keeps_prev_signals(monkeypatch):
    """空映射 → 沿用上一帧的实时信号（实体现值不闪 unknown）。"""
    li_api, mod = _mod(monkeypatch)
    api = _api(li_api)
    prev = {"vss": {"battery_level": {"value": 62},
                    "inside_temp": {"value": 21}},
            "vss_polled_at": "2026-12-27 02:00:00"}
    data = _drive_m01(mod, api, {}, prev=prev)
    assert data["vss"]["battery_level"]["value"] == 62
    assert data["vss"]["inside_temp"]["value"] == 21
    assert data["vss_polled_at"] == "2026-12-27 02:00:00"


def test_empty_mapping_marks_skipped(monkeypatch):
    """空映射要在 diagnostics 里说清「本轮没数据」（不是静默假成功）。"""
    li_api, mod = _mod(monkeypatch)
    api = _api(li_api)
    data = _drive_m01(mod, api, {}, prev={"vss": {"battery_level": {"value": 3}}})
    assert "real-time-state" in data["vss_skipped"]
    assert "沿用上一帧" in data["vss_skipped"]


def test_empty_mapping_no_prev_is_empty(monkeypatch):
    """首次就空且没有上一帧 → 没有可沿用的信号（不能凭空造）。"""
    li_api, mod = _mod(monkeypatch)
    api = _api(li_api)
    data = _drive_m01(mod, api, None)
    assert "battery_level" not in data["vss"]
    assert data["vss_polled_at"] is None
    assert "real-time-state" in data["vss_skipped"]


def test_empty_mapping_does_not_resurrect_stale_only_keys(monkeypatch):
    """空映射沿用的是**上一帧整体**，不会把更早的信号翻出来（只沿一帧）。"""
    li_api, mod = _mod(monkeypatch)
    api = _api(li_api)
    prev = {"vss": {"battery_level": {"value": 10}}}
    data = _drive_m01(mod, api, {}, prev=prev)
    assert set(data["vss"]) & {"battery_level"} == {"battery_level"}
    # 上一帧本身没被就地改动（派生信号只加在新副本上）
    assert prev["vss"] == {"battery_level": {"value": 10}}


def test_empty_mapping_keeps_prev_derived_value(monkeypatch):
    """沿用上一帧后，派生信号不覆盖已有值（续航总值保持上一帧结论）。"""
    li_api, mod = _mod(monkeypatch)
    api = _api(li_api)
    prev = {"vss": {"range_total_cltc": {"value": 512, "computed": True,
                                         "ts": "x"}}}
    data = _drive_m01(mod, api, {}, prev=prev)
    assert data["vss"]["range_total_cltc"]["value"] == 512


def test_non_empty_mapping_drops_prev_only_keys(monkeypatch):
    """边界：本次映射**有**数据时只铺本次的键 —— 端上摘掉的信号要能消失。"""
    li_api, mod = _mod(monkeypatch)
    api = _api(li_api)
    prev = {"vss": {"inside_temp": {"value": 30},
                    "vss_polled_at": "2026-12-27 02:00:00"}}
    data = _drive_m01(mod, api, {"battery_level": {"value": 77}}, prev=prev)
    assert data["vss"]["battery_level"]["value"] == 77
    assert "inside_temp" not in data["vss"]
    assert "vss_skipped" not in data


def test_non_empty_mapping_has_no_skipped_mark(monkeypatch):
    """有数据时不得留下 skipped 标记（否则 diagnostics 会误报本轮没数据）。"""
    li_api, mod = _mod(monkeypatch)
    api = _api(li_api)
    data = _drive_m01(mod, api, {"battery_level": {"value": 77}})
    assert data.get("vss_skipped") is None


# ------------------------------------------------------------- 源码守卫
def test_m01_vss_assign_is_conditional(monkeypatch):
    """守卫：M 系 `data["vss"]` 的赋值必须是「有映射用它，否则用上一帧」。"""
    body = ast.unparse(_method("_async_update_data"))
    assert "dict(_mapped_m or {})" not in body, "空帧清空整帧的老写法回潮了"
    assigns = []
    for node in ast.walk(_method("_async_update_data")):
        if isinstance(node, ast.Assign):
            for target in node.targets:
                if isinstance(target, ast.Subscript) and "vss" in ast.unparse(target):
                    assigns.append(ast.unparse(node.value))
    assert any("_prev_m" in src for src in assigns), assigns


def test_m01_prev_frame_read_from_self_data(monkeypatch):
    """守卫：上一帧必须取自 `self.data`（不能另造缓存，否则与离线分支分叉）。"""
    body = ast.unparse(_method("_async_update_data"))
    assert "_prev_m = (self.data or {}).get(" in body
    assert "_prev_m" in body


def test_skip_mark_only_in_empty_branch(monkeypatch):
    """守卫：`vss_skipped` 的 M 系写法必须在 `not _mapped_m` 分支里。"""
    src = COORD.read_text(encoding="utf-8")
    tree = ast.parse(src)
    found = False
    for node in ast.walk(tree):
        if not isinstance(node, ast.If):
            continue
        if "_mapped_m" not in ast.unparse(node.test):
            continue
        body_src = " ".join(ast.unparse(n) for n in node.body)
        if "vss_skipped" in body_src:
            found = True
    assert found, "找不到空映射分支里的 vss_skipped"
