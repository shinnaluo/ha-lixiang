"""布尔标志的「字符串白名单」判定收口测试（2026-12-26 自检第 36 轮新增）

★ 背景：`flag_values`（第 32 轮）之后，仍有几处用**字符串白名单**判布尔：

    · `switch.py`  预约充电 / 电池保温 is_on：`str(v).lower() in ("1", "true")`
    · `coordinator.py` 在线探测 `_async_online`：`str(v).lower() in ("true", "1")`
    · `coordinator.py` vehicle_status 的 VSS 兜底：同上（两处）
    · `vehicle_role.py` `_is_receiver`：`in (True, 1, "1", "true")`

  服务端偶发小数形态（"1.0"）与浮点（1.0）时，`"1.0" not in ("1","true")`
  → 读到「关 / 离线」：用户开着预约充电，HA 显示关；车辆在线，被当成离线
  （还会连带把通知轮询降频到 300s）。词形态 "on" / 带空白的 " 1 " 同理。

★ 本文件守卫：

  ① 归一后：小数字符串 / 浮点 / 带空白 / 词形态都读成「开」
  ② 认不出的脏值保持旧口径（开关 → 关、在线 → 离线），不引入 unknown 抖动
  ③ 四个文件都真的调 `flag_values`，不再有 `("true", "1")` 这类白名单
"""
from __future__ import annotations

import ast
import importlib.util
import io
import sys
import tokenize
import types
from pathlib import Path

import pytest

_INTEG = Path(__file__).resolve().parent.parent / "custom_components" / "lixiang_auto"

_ON_FORMS = ["1", "1.0", 1, 1.0, True, " 1 ", "true", "True", "on", "yes", "open", "2"]
_OFF_FORMS = ["0", "0.0", 0, 0.0, False, "", "false", "off", "no", "closed", " -0.0 "]
_GARBAGE = [None, "未知", "信号缺失", [], {}]
_GARBAGE_NO_NONE = _GARBAGE[1:]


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
    """构造最小 homeassistant 包，使 switch.py 能 import（只桩 import 期会求值的类）。"""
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
    _sub("homeassistant.const", PERCENTAGE="%", UnitOfTemperature=types.SimpleNamespace(CELSIUS="CELSIUS"))
    _sub("homeassistant.config_entries", ConfigEntry=_Base)
    _sub("homeassistant.exceptions", HomeAssistantError=Exception)
    for extra in ("homeassistant.helpers", "homeassistant.util", "homeassistant.util.dt"):
        _sub(extra)
    _sub("homeassistant.helpers.device_registry", DeviceInfo=_Base, async_get=lambda *a, **k: None)
    _sub("homeassistant.helpers.entity_platform", AddEntitiesCallback=_Base)
    _sub("homeassistant.helpers.update_coordinator",
         CoordinatorEntity=_CoordinatorEntity, CoordinatorUpdateFailed=Exception)
    _sub("homeassistant.helpers.entity", Entity=_Entity)
    _sub("homeassistant.components.switch", SwitchEntity=_Entity)


# ---------------------------------------------------------------------------
# ① / ② switch 的预约充电、电池保温
# ---------------------------------------------------------------------------

@pytest.fixture(scope="module")
def switch_mod(pkg):
    """真实加载 switch.py（最小 HA 桩，与 test_charge_readonly 同一范式）。"""
    _install_ha_stubs()
    gate = _load("gate")
    gate.require_control = lambda f: f
    m = _load("switch")
    if hasattr(m, "require_control"):
        m.require_control = lambda f: f
    return m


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


_CASES = [("__SCHEDULED__", "scheduled_charge_switch"),
          ("__INSULATION__", "battery_insulation")]


@pytest.mark.parametrize("control_type,state_key", _CASES)
@pytest.mark.parametrize("raw", _ON_FORMS)
def test_switch_reads_server_form_as_on(switch_mod, control_type, state_key, raw):
    ent = _switch(switch_mod, control_type, state_key, {state_key: {"value": raw}})
    assert ent.is_on is True


@pytest.mark.parametrize("control_type,state_key", _CASES)
@pytest.mark.parametrize("raw", _OFF_FORMS)
def test_switch_reads_off_forms_as_off(switch_mod, control_type, state_key, raw):
    ent = _switch(switch_mod, control_type, state_key, {state_key: {"value": raw}})
    assert ent.is_on is False


@pytest.mark.parametrize("control_type,state_key", _CASES)
@pytest.mark.parametrize("raw", _GARBAGE_NO_NONE)
def test_switch_keeps_old_default_for_garbage(switch_mod, control_type, state_key, raw):
    """认不出的值仍旧按「关」——本轮只修读法，不改 unknown 语义。"""
    ent = _switch(switch_mod, control_type, state_key, {state_key: {"value": raw}})
    assert ent.is_on is False


@pytest.mark.parametrize("control_type,state_key", _CASES)
def test_switch_value_none_is_unknown(switch_mod, control_type, state_key):
    """信号缺失（value is None）仍是 unknown，不是「关」。"""
    ent = _switch(switch_mod, control_type, state_key, {state_key: {"value": None}})
    assert ent.is_on is None


@pytest.mark.parametrize("raw", _ON_FORMS)
def test_m_series_charge_appointment_fallback(switch_mod, raw):
    """M 系回退键 `charge_appointment` 走同一读法。"""
    ent = _switch(switch_mod, "__SCHEDULED__", "scheduled_charge_switch",
                  {"charge_appointment": {"value": raw}})
    assert ent.is_on is True


def test_switch_flag_helper_and_import(switch_mod):
    assert switch_mod._flag_off_default("1.0") is True
    assert switch_mod._flag_off_default("脏") is False
    assert switch_mod.coerce_flag_number is not None


# ---------------------------------------------------------------------------
# ③ coordinator：在线探测与 vehicle_status 兜底
# ---------------------------------------------------------------------------

def _extract(name: str, kind) -> ast.AST:
    tree = ast.parse((_INTEG / "coordinator.py").read_text(encoding="utf-8"))
    for node in ast.walk(tree):
        if isinstance(node, kind) and getattr(node, "name", None) == name:
            return node
    raise AssertionError(f"coordinator.py 里找不到 {name}")


@pytest.fixture(scope="module")
def coord_ns(pkg):
    """AST 抽 `_online_flag` 与 `_async_online`，注入纯依赖后真跑。"""
    fv = sys.modules["lixiang_auto.flag_values"]

    class _Log:
        def debug(self, *a):
            pass

    ns = {
        "coerce_flag_number": fv.coerce_flag_number,
        "_LOGGER": _Log(),
        "_fail_if_credential": lambda err: None,
    }
    src = "\n".join(ast.unparse(_extract(n, t)) for n, t in
                    (("_online_flag", ast.FunctionDef),
                     ("_async_online", ast.AsyncFunctionDef)))
    exec(compile(src, "<coordinator-extract>", "exec"), ns)
    return ns


@pytest.mark.parametrize("raw", _ON_FORMS)
def test_online_flag_pure(coord_ns, raw):
    assert coord_ns["_online_flag"](raw) == 1


@pytest.mark.parametrize("raw", _OFF_FORMS + _GARBAGE)
def test_online_flag_pure_off(coord_ns, raw):
    """认不出的值仍按 0（离线），与改动前一致。"""
    assert coord_ns["_online_flag"](raw) == 0


class _Api:
    def __init__(self, sigs):
        self._sigs = sigs

    def get_vss_state(self, paths):
        return self._sigs


class _Hass:
    async def async_add_executor_job(self, fn, *a):
        return fn(*a)


def _online(coord_ns, sigs, *, raise_err=None):
    import asyncio

    api = _Api(sigs)
    if raise_err:
        api.get_vss_state = lambda paths: (_ for _ in ()).throw(raise_err)
    self_ = types.SimpleNamespace(
        li_api=api, hass=_Hass(), PRESENCE_PATHS=["online_5g", "online_xcu"],
    )
    return asyncio.run(coord_ns["_async_online"](self_))


@pytest.mark.parametrize("raw", _ON_FORMS)
def test_async_online_any_channel_on(coord_ns, raw):
    assert _online(coord_ns, {"online_5g": {"value": raw}}) is True


def test_async_online_all_off_is_false(coord_ns):
    assert _online(coord_ns, {
        "online_5g": {"value": "0"},
        "online_xcu": {"value": "false"},
    }) is False


def test_async_online_one_channel_on_wins(coord_ns):
    """任一通道在线即在线（5G 在线、xcu 离线）。"""
    assert _online(coord_ns, {
        "online_5g": {"value": "1.0"},
        "online_xcu": {"value": 0},
    }) is True


def test_async_online_garbage_stays_false(coord_ns):
    """脏值不算证据：仍旧全 False → 离线（不改语义）。"""
    assert _online(coord_ns, {"online_5g": {"value": "未知"}}) is False


def test_async_online_no_value_is_unknown(coord_ns):
    assert _online(coord_ns, {"online_5g": {"value": None}}) is None


def test_async_online_probe_failure_is_unknown(coord_ns):
    assert _online(coord_ns, {}, raise_err=RuntimeError("boom")) is None


# ---------------------------------------------------------------------------
# ④ vehicle_role._is_receiver
# ---------------------------------------------------------------------------

@pytest.fixture(scope="module")
def vrole(pkg):
    return _load("vehicle_role")


@pytest.mark.parametrize("key", ["isReceiver", "receiver", "isTransferReceiver"])
@pytest.mark.parametrize("raw", _ON_FORMS)
def test_is_receiver_reads_server_forms(vrole, key, raw):
    assert vrole._is_receiver({key: raw}) is True


@pytest.mark.parametrize("raw", _OFF_FORMS + _GARBAGE)
def test_is_receiver_defaults_to_owner(vrole, raw):
    """拿不到/读不懂就按 Owner（与 App 默认分支一致）。"""
    for key in ("isReceiver", "receiver", "isTransferReceiver"):
        assert vrole._is_receiver({key: raw}) is False
    assert vrole._is_receiver({}) is False
    assert vrole._is_receiver(None or {}) is False


# ---------------------------------------------------------------------------
# ⑤ 源码守卫：白名单写法必须消失，统一走 flag_values
# ---------------------------------------------------------------------------

_SKIP = frozenset({
    tokenize.COMMENT, tokenize.NL, tokenize.NEWLINE, tokenize.INDENT,
    tokenize.DEDENT, tokenize.ENCODING,
})


def _code_tokens(name: str) -> list[str]:
    src = (_INTEG / f"{name}.py").read_text(encoding="utf-8")
    return [t.string for t in tokenize.generate_tokens(io.StringIO(src).readline)
            if t.type not in _SKIP]


@pytest.mark.parametrize("mod", ["switch", "coordinator", "vehicle_role"])
def test_no_string_whitelist_left(mod):
    toks = _code_tokens(mod)
    assert "coerce_flag_number" in toks
    # `in ("true", "1")` / `in ("1", "true")` / `in (True, 1, "1", "true")`
    for pair in (('"true"', '"1"'), ('"1"', '"true"')):
        for i in range(len(toks) - 1):
            if toks[i] == pair[0] and toks[i + 1] == pair[1]:
                raise AssertionError(f"{mod}.py 仍有字符串白名单 {pair}")


@pytest.mark.parametrize("mod", ["switch", "vehicle_role"])
def test_modules_import_the_shared_table(mod):
    toks = _code_tokens(mod)
    for i in range(len(toks) - 3):
        if toks[i] == "from" and toks[i + 1] == "flag_values":
            return
        if toks[i] == "from" and toks[i + 1] == "." and toks[i + 2] == "flag_values":
            return
    raise AssertionError(f"{mod}.py 未从 flag_values 导入归一函数")
