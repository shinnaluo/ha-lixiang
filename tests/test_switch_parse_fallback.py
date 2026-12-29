"""`is_on` 解析失败兜底的「非空即真」修正测试（2026-12-26 自检第 37 轮新增）

★ 背景：`switch.py` 的 `is_on` 里三处数值解析失败兜底仍是 `bool(...)`：

    · 通用开关分支（方向盘加热 / 空调除雪除冰…）：`vss_val = bool(v)`
    · 后视镜加热 `_nz`：`except ...: return bool(vv)`
    · 后视镜折叠 `_fold`：`except ...: return bool(vv)`

  `bool("false")` / `bool("off")` 都是 **True** —— 服务端一旦把开关状态
  回成词形态（同一个 `ac_defrost` 信号在 `climate.py` 里出现过 "false"，
  见第 32 轮的 `defrost` 属性），空调除雪除冰、后视镜加热都会在 App
  已关闭时依然亮着；而 `climate` 走 `flag_values.as_flag()` 判的是「关」
  → 同一份数据在同一个页面上给出相反结论。

★ 本文件守卫：

  ① 通用开关分支：词形态 true/on → 开，false/off → 关，认不出 → unknown
  ② 后视镜加热（单向语义）：词形态从归一表读，认不出 → unknown
  ③ 后视镜折叠（`ctrlValue` 的 OFF=收起 与布尔 false 方向相反）：
     字形态一律 unknown，绝不猜「开」
  ④ 源码里不再有 `bool(v)` / `bool(vv)` 兜底，且仍从 `flag_values` 取归一
"""
from __future__ import annotations

import importlib.util
import io
import sys
import tokenize
import types
from pathlib import Path

import pytest

_INTEG = Path(__file__).resolve().parent.parent / "custom_components" / "lixiang_auto"

_ON_WORDS = ["true", "TRUE", "on", "yes", "open"]
_OFF_WORDS = ["false", "FALSE", "off", "no", "closed"]
_GARBAGE = ["未知", "信号缺失", "关闭", "---", [], {}]


def _load(mod_name: str):
    spec = importlib.util.spec_from_file_location(
        f"lixiang_auto.{mod_name}", _INTEG / f"{mod_name}.py"
    )
    mod = importlib.util.module_from_spec(spec)
    sys.modules[f"lixiang_auto.{mod_name}"] = mod
    spec.loader.exec_module(mod)
    return mod


@pytest.fixture(scope="module")
def pkg():
    p = types.ModuleType("lixiang_auto")
    p.__path__ = [str(_INTEG)]
    sys.modules["lixiang_auto"] = p
    _load("flag_values")
    return p


def _install_ha_stubs() -> None:
    """最小 homeassistant 包，使 switch.py 的 import 期求值能过。"""
    ha = types.ModuleType("homeassistant")
    sys.modules["homeassistant"] = ha

    class _Base:
        def __init__(self, *a, **k):
            pass

    class _CoordinatorEntity:
        decorator = staticmethod(lambda f: f)

        def __init__(self, coordinator=None, *a, **k):
            self.coordinator = coordinator

        @property
        def available(self):
            return True

    class _Entity(_Base):
        _attr_has_entity_name = False

        def async_write_ha_state(self):
            pass

    def _sub(name, **attrs):
        m = types.ModuleType(name)
        for k, v in attrs.items():
            setattr(m, k, v)
        sys.modules[name] = m
        return m

    _sub("homeassistant.core", HomeAssistant=_Base, callback=lambda f: f)
    _sub("homeassistant.const", PERCENTAGE="%",
         UnitOfTemperature=types.SimpleNamespace(CELSIUS="CELSIUS"))
    _sub("homeassistant.config_entries", ConfigEntry=_Base)
    _sub("homeassistant.exceptions", HomeAssistantError=Exception)
    for extra in ("homeassistant.helpers", "homeassistant.util", "homeassistant.util.dt"):
        _sub(extra)
    _sub("homeassistant.helpers.device_registry", DeviceInfo=_Base,
         async_get=lambda *a, **k: None)
    _sub("homeassistant.helpers.entity_platform", AddEntitiesCallback=_Base)
    _sub("homeassistant.helpers.update_coordinator",
         CoordinatorEntity=_CoordinatorEntity, CoordinatorUpdateFailed=Exception)
    _sub("homeassistant.helpers.entity", Entity=_Entity)
    _sub("homeassistant.components.switch", SwitchEntity=_Entity)


@pytest.fixture(scope="module")
def switch_mod(pkg):
    _install_ha_stubs()
    gate = _load("gate")
    gate.require_control = lambda f: f
    m = _load("switch")
    if hasattr(m, "require_control"):
        m.require_control = lambda f: f
    return m


@pytest.fixture(scope="module")
def flag_values(pkg):
    return sys.modules["lixiang_auto.flag_values"]


def _switch(switch_mod, control_type, state_key, vss):
    coordinator = types.SimpleNamespace(data={"vss": vss})
    ent = switch_mod.LiCarSwitch(
        coordinator, None, None, "TESTVIN0000000000",
        suffix="s", name="n", icon="mdi:x",
        state_key=state_key, control_type=control_type,
    )
    ent._optimistic_on = None
    ent._optimistic_until = 0.0
    return ent


# ---------------------------------------------------------------------------
# ① 通用开关分支（方向盘加热 / 除雪除冰：VSS 回 OnOff 词形态）
# ---------------------------------------------------------------------------

_GENERIC = [("strgWhlHeatSw", "wheel_heat"), ("dfstSw", "ac_defrost")]


@pytest.mark.parametrize("control_type,state_key", _GENERIC)
@pytest.mark.parametrize("raw", _ON_WORDS)
def test_generic_word_on_is_on(switch_mod, control_type, state_key, raw):
    ent = _switch(switch_mod, control_type, state_key, {state_key: {"value": raw}})
    assert ent.is_on is True


@pytest.mark.parametrize("control_type,state_key", _GENERIC)
@pytest.mark.parametrize("raw", _OFF_WORDS)
def test_generic_word_off_is_off(switch_mod, control_type, state_key, raw):
    """改前 `bool("false")` → True：App 已关，HA 却显示「开」。"""
    ent = _switch(switch_mod, control_type, state_key, {state_key: {"value": raw}})
    assert ent.is_on is False


@pytest.mark.parametrize("control_type,state_key", _GENERIC)
@pytest.mark.parametrize("raw", _GARBAGE)
def test_generic_unparsable_is_unknown(switch_mod, control_type, state_key, raw):
    """中文状态串这类认不出的形态给 unknown，不凭「非空」猜开。"""
    ent = _switch(switch_mod, control_type, state_key, {state_key: {"value": raw}})
    assert ent.is_on is None


@pytest.mark.parametrize("control_type,state_key", _GENERIC)
@pytest.mark.parametrize("raw,expected", [("0", False), ("0.0", False), (0, False),
                                          ("2", True), (3, True), (True, True)])
def test_generic_numeric_path_unchanged(switch_mod, control_type, state_key,
                                        raw, expected):
    """数字路径（int(float(v)) != 0）语义不变。"""
    ent = _switch(switch_mod, control_type, state_key, {state_key: {"value": raw}})
    assert ent.is_on is expected


# ---------------------------------------------------------------------------
# ② 后视镜加热（单向语义：非 0 = 加热中）
# ---------------------------------------------------------------------------

_MIRROR_KEYS = {"__RM_CTRL__": ("mirror_heat_left", "mirror_heat_right"),
                "__RM_FOLD__": ("mirror_left", "mirror_right")}


def _mirror_switch(switch_mod, control_type, state_key, left, right):
    """按 control_type 铺左/右路信号（`is_on` 的主 state_key 必须先存在）。"""
    lk, rk = _MIRROR_KEYS[control_type]
    vss = {}
    if left is not None:
        vss[lk] = {"value": left}
    if right is not None:
        vss[rk] = {"value": right}
    return _switch(switch_mod, control_type, state_key, vss)


@pytest.mark.parametrize("raw", _OFF_WORDS)
def test_mirror_heat_word_off(switch_mod, raw):
    ent = _mirror_switch(switch_mod, "__RM_CTRL__", "mirror_heat_left", raw, None)
    assert ent.is_on is False


@pytest.mark.parametrize("raw", _ON_WORDS)
def test_mirror_heat_word_on(switch_mod, raw):
    ent = _mirror_switch(switch_mod, "__RM_CTRL__", "mirror_heat_left", raw, "0")
    assert ent.is_on is True


@pytest.mark.parametrize("raw", _GARBAGE)
def test_mirror_heat_unparsable_unknown(switch_mod, raw):
    """两路都认不出 → unknown（改前 `bool("未知")` → True）。"""
    ent = _mirror_switch(switch_mod, "__RM_CTRL__", "mirror_heat_left", raw, raw)
    assert ent.is_on is None


def test_mirror_heat_one_side_known(switch_mod):
    """一路关、一路认不出 → 关（不因脏值翻成开）。"""
    ent = _mirror_switch(switch_mod, "__RM_CTRL__", "mirror_heat_left", "0", "未知")
    assert ent.is_on is False


# ---------------------------------------------------------------------------
# ③ 后视镜折叠（on = 收起；`ctrlValue` 的 "OFF"=收起，与布尔 false 方向相反）
# ---------------------------------------------------------------------------

@pytest.mark.parametrize("raw", [*_ON_WORDS, *_OFF_WORDS])
def test_mirror_fold_word_is_unknown(switch_mod, raw):
    """字形态方向歧义（"OFF" 既可能指收起也可能是假值）→ 不猜，unknown。"""
    ent = _mirror_switch(switch_mod, "__RM_FOLD__", "mirror_left", raw, raw)
    assert ent.is_on is None


@pytest.mark.parametrize("raw,expected", [(1, True), ("1", True), (0, False), ("0", False),
                                          ("0.0", False), (2, False)])
def test_mirror_fold_numeric_path_unchanged(switch_mod, raw, expected):
    """数字路径（1 = 收起）语义不变。"""
    ent = _mirror_switch(switch_mod, "__RM_FOLD__", "mirror_left", raw, None)
    assert ent.is_on is expected


def test_mirror_fold_one_folded_is_on(switch_mod):
    ent = _mirror_switch(switch_mod, "__RM_FOLD__", "mirror_left", 1, "off")
    assert ent.is_on is True


# ---------------------------------------------------------------------------
# ④ 与 climate 同一张归一表 + 源码守卫
# ---------------------------------------------------------------------------

@pytest.mark.parametrize("raw,expected", [("false", False), ("off", False),
                                          ("true", True), ("on", True),
                                          ("未知", None)])
def test_parse_failed_flag_matches_flag_values(switch_mod, flag_values, raw, expected):
    """开关兜底与 `climate.defrost` 用的是同一张表 —— 同一信号不会给出相反结论。"""
    assert switch_mod._parse_failed_flag(raw) is expected
    assert flag_values.as_flag(raw) is expected


def test_switch_source_has_no_bool_fallback():
    """`is_on` 里不得再出现 `bool(v)` / `bool(vv)` 兜底（token 级，避开注释误伤）。"""
    src = (_INTEG / "switch.py").read_text(encoding="utf-8")
    toks = [t.string for t in tokenize.generate_tokens(io.StringIO(src).readline)
            if t.type not in (tokenize.COMMENT, tokenize.NL, tokenize.NEWLINE)]
    seq = " ".join(toks)
    assert "bool ( v )" not in seq
    assert "bool ( vv )" not in seq


def test_switch_imports_flag_values():
    src = (_INTEG / "switch.py").read_text(encoding="utf-8")
    assert "from .flag_values import coerce_flag_number" in src
    assert "def _parse_failed_flag(" in src
