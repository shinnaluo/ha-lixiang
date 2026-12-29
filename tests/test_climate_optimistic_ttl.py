"""空调实体的「乐观关闭」必须带 TTL —— 自检第 38 轮.

★ 缺陷（本测试锁定）：
  `LiCarClimate.hvac_mode` 原先写的是

      if self._optimistic_on is False:
          return HVACMode.OFF

  —— **不看 `_optimistic_until`**。而 `_optimistic_on` 全库只有三处赋值：
  初始 None、`async_turn_off` 置 False、`_send_ac_on` 置 True；唯一的清零点
  是 `_dispatch` 的**命令失败**分支。于是：

    ① 从 HA 关空调后，命令被车端忽略（或车内有人重新开机 / 定时任务开机 /
       家人在 App 里开机）→ VSS 明明报 ac_on=1，HA 仍永久显示「关闭」；
    ② `async_set_temperature` 里 `if self._optimistic_on is False or ...` 也据此
       短路 → 调到温度只写进 UI、**一条命令都不发**（点了没反应）。

  同模块的 `_optimistic_temp` 与 cover / switch 的乐观布尔都按 TTL 失效
  （见 `OPTIMISTIC_TTL` 注释与 `tests/test_optimistic.py` 的「③ 超过 TTL
  → 无条件用 VSS」），只有这一个布尔漏了。

修法：抽 `_optimistic_switch()` —— TTL 内返回乐观值，过期即清空
`_optimistic_on` / `_optimistic_mode` 并返回 None（交回 VSS）。
`async_set_temperature` 还必须在动 `_optimistic_until` **之前**结算，
否则给乐观温度刷新时间戳会把早已过期的「乐观关闭」一起续命。
"""

from __future__ import annotations

import ast
import asyncio
import copy
import re
import time
import types
from pathlib import Path

import pytest

INTEG = Path(__file__).resolve().parent.parent / "custom_components" / "lixiang_auto"
SRC = (INTEG / "climate.py").read_text(encoding="utf-8")
TREE = ast.parse(SRC)

ATTR_TEMPERATURE = "temperature"

# 第 55 轮：空调读法助手走 `flag_values.coerce_flag_number`（纯函数模块，可直接导入）
from flag_values import coerce_flag_number as _coerce_flag_number


# ---------- 从真实源码里抽函数（不 import HA） ----------

def _class(name: str) -> ast.ClassDef:
    for node in TREE.body:
        if isinstance(node, ast.ClassDef) and node.name == name:
            return node
    raise AssertionError(f"climate.py 里没有 class {name}")


def _method(cls: ast.ClassDef, name: str) -> ast.FunctionDef:
    for node in ast.walk(cls):
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) and node.name == name:
            return node
    raise AssertionError(f"{cls.name} 里没有 {name}")


def _module_consts(names: set[str]) -> dict:
    out: dict = {}
    for node in TREE.body:
        if not isinstance(node, ast.Assign):
            continue
        for tgt in node.targets:
            if isinstance(tgt, ast.Name) and tgt.id in names:
                out[tgt.id] = ast.literal_eval(node.value)
    return out


def _module_func(name: str) -> ast.FunctionDef:
    """模块级纯函数（不是类方法）—— 例如第 55 轮加的空调读法助手。"""
    for node in TREE.body:
        if isinstance(node, ast.FunctionDef) and node.name == name:
            return node
    raise AssertionError(f"climate.py 里没有模块级函数 {name}")


def _compile(node: ast.FunctionDef) -> types.FunctionType:
    node = copy.deepcopy(node)
    node.decorator_list = []           # 去掉 @property / @require_control
    mod = ast.Module(body=[node], type_ignores=[])
    ast.fix_missing_locations(mod)
    return mod


class _HVACMode:
    """HVACMode 桩：用字符串，避免 `self._optimistic_mode or HVACMode.OFF` 的真值歧义。"""

    OFF = "off"
    COOL = "cool"
    HEAT = "heat"
    AUTO = "auto"


CONSTS = _module_consts({
    "MIN_TEMP", "MAX_TEMP", "DEFAULT_TEMP", "OPTIMISTIC_TTL",
    "KEY_AC_ON", "KEY_FAN_SPEED", "KEY_SET_TEMP", "KEY_INSIDE_TEMP",
})
assert CONSTS["OPTIMISTIC_TTL"] > 0, "climate.py 缺 OPTIMISTIC_TTL"


def _ns() -> dict:
    ns = dict(CONSTS)
    ns.update(HVACMode=_HVACMode, ATTR_TEMPERATURE=ATTR_TEMPERATURE,
              coerce_flag_number=_coerce_flag_number)
    return ns


def _load(cls_mod: ast.Module, ns: dict) -> None:
    exec(compile(cls_mod, "<climate>", "exec"), ns)   # noqa: S102


_CLS = _class("LiCarClimate")

_HVAC_NS = _ns()
_load(_compile(_method(_CLS, "hvac_mode")), _HVAC_NS)
_load(_compile(_method(_CLS, "_ac_running")), _HVAC_NS)
_load(_compile(_method(_CLS, "async_set_temperature")), _HVAC_NS)


def _legacy_optimistic_switch(self):
    """旧版（第 37 轮及以前）没有 `_optimistic_switch` —— 裸读乐观值.

    回退 climate.py 后，行为测试会如实变红（而不是在收集阶段整模块报错），
    这样「改前必红」才数得清到底是几条断言在守这条缺陷。
    """
    return self._optimistic_on


try:
    _SWITCH_MOD = _compile(_method(_CLS, "_optimistic_switch"))
except AssertionError:                       # 旧版没有这个 helper
    _HVAC_NS["_optimistic_switch"] = _legacy_optimistic_switch
    _SWITCH_BODY = ""
else:
    _load(_SWITCH_MOD, _HVAC_NS)
    _SWITCH_BODY = ast.unparse(_method(_CLS, "_optimistic_switch"))


def _legacy_ac_on_state(val):
    """旧口径（第 54 轮及以前）：数字 ==1 才运行；认不出的串「非空即真」。"""
    try:
        return int(float(val)) == 1
    except (TypeError, ValueError):
        return str(val).strip().upper() not in ("0", "OFF", "FALSE")


def _legacy_fan_speed_running(val):
    """旧口径：数字 >0 才运行；认不出的串「非空即真」。"""
    try:
        return int(float(val)) > 0
    except (TypeError, ValueError):
        return str(val).strip().upper() not in ("0", "OFF", "FALSE", "CLOSED", "NONE")


for _helper, _legacy in (("_ac_on_state", _legacy_ac_on_state),
                         ("_fan_speed_running", _legacy_fan_speed_running)):
    try:
        _load(_compile(_module_func(_helper)), _HVAC_NS)
    except AssertionError:      # 旧版没有这些助手 → 如实按旧口径变红
        _HVAC_NS[_helper] = _legacy


class FakeClimate:
    """最小 self 桩 —— 只提供被测函数真正用到的东西。"""

    def __init__(self, vss=None, *, optimistic_on=None, mode=None, until=None):
        self.coordinator = types.SimpleNamespace(data={"vss": vss or {}})
        self._optimistic_on = optimistic_on
        self._optimistic_mode = mode
        self._optimistic_temp = None
        self._optimistic_until = 0.0 if until is None else until
        self.sent: list = []
        self.writes = 0

    # 真实实现（同样从源码抽，保证行为与线上一致）
    _ac_running = _HVAC_NS["_ac_running"]
    _optimistic_switch = _HVAC_NS["_optimistic_switch"]
    hvac_mode = property(_HVAC_NS["hvac_mode"])
    async_set_temperature = _HVAC_NS["async_set_temperature"]

    def _sig(self, key):
        sig = (self.coordinator.data or {}).get("vss", {}).get(key)
        return None if not sig else sig.get("value")

    def _read_target_temperature(self) -> float:
        return 26.0

    def _uses_limesh_ac(self) -> bool:
        return False

    async def _send_ac_on(self, temp, mode=None):
        self.sent.append(("on", temp, mode))
        self._optimistic_on = True
        self._optimistic_mode = mode if mode not in (None, "off") else "cool"

    def async_write_ha_state(self):     # HA 里这就是同步方法
        self.writes += 1


def _vss(on=None, inside=None, target=None, fan=None) -> dict:
    vss: dict = {}
    if on is not None:
        vss["ac_on"] = {"value": on, "ts": "2026-12-26 10:00:00"}
    if inside is not None:
        vss["inside_temp"] = {"value": inside}
    if target is not None:
        vss["ac_set_temp"] = {"value": target}
    if fan is not None:
        vss["ac_fan_speed"] = {"value": fan}
    return vss


def _fresh() -> float:
    return time.monotonic() + CONSTS["OPTIMISTIC_TTL"] - 1


def _stale() -> float:
    return time.monotonic() - 1


# ---------- ① `_optimistic_switch` 的 TTL 语义 ----------

class TestOptimisticSwitchTTL:
    def test_none_stays_none(self):
        ent = FakeClimate(until=_fresh())
        assert ent._optimistic_switch() is None

    def test_fresh_true(self):
        ent = FakeClimate(optimistic_on=True, until=_fresh())
        assert ent._optimistic_switch() is True

    def test_fresh_false(self):
        ent = FakeClimate(optimistic_on=False, until=_fresh())
        assert ent._optimistic_switch() is False

    def test_stale_true_is_dropped(self):
        ent = FakeClimate(optimistic_on=True, mode="cool", until=_stale())
        assert ent._optimistic_switch() is None
        assert ent._optimistic_on is None

    def test_stale_false_is_dropped(self):
        """★ 本缺陷的正身：关过空调、TTL 早过了，乐观值必须让位。"""
        ent = FakeClimate(optimistic_on=False, until=_stale())
        assert ent._optimistic_switch() is None
        assert ent._optimistic_on is None

    def test_stale_clears_mode_too(self):
        ent = FakeClimate(optimistic_on=False, mode="off", until=_stale())
        ent._optimistic_switch()
        assert ent._optimistic_mode is None, "过期后模式也要清，否则 hvac_mode 仍报 off"

    def test_default_zero_timestamp_is_expired(self):
        """`__init__` 的 `_optimistic_until = 0.0` 视为已过期，不会卡死。"""
        ent = FakeClimate(optimistic_on=True, until=0.0)
        assert ent._optimistic_switch() is None

    def test_does_not_touch_optimistic_temp(self):
        """温度乐观值有自己的失效路径（`_read_target_temperature`），不能被顺手清。"""
        ent = FakeClimate(optimistic_on=False, until=_stale())
        ent._optimistic_temp = 24.0
        ent._optimistic_switch()
        assert ent._optimistic_temp == 24.0

    def test_keeps_value_after_first_call(self):
        """TTL 内连续读不应产生副作用。"""
        ent = FakeClimate(optimistic_on=False, mode="off", until=_fresh())
        assert ent._optimistic_switch() is False
        assert ent._optimistic_switch() is False
        assert ent._optimistic_mode == "off"


# ---------- ② `hvac_mode` 不再被乐观关闭钉死 ----------

class TestHvacModeHonoursTTL:
    def test_stale_off_with_car_ac_on_is_not_off(self):
        """★ 用户场景：HA 里关过空调 → 车机/App 又开了 → 必须跟着 VSS 走。"""
        ent = FakeClimate(_vss(on="1", inside=30, target=24),
                          optimistic_on=False, mode="off", until=_stale())
        assert ent.hvac_mode != _HVACMode.OFF, "过期乐观关闭把实体永久钉在 off"
        assert ent.hvac_mode == _HVACMode.COOL

    def test_stale_off_with_car_ac_off_stays_off(self):
        ent = FakeClimate(_vss(on="0"), optimistic_on=False, mode="off",
                          until=_stale())
        assert ent.hvac_mode == _HVACMode.OFF

    def test_stale_off_with_missing_signal_stays_off(self):
        """无信号时不猜「开」：清掉乐观值后 `_optimistic_mode` 为 None → OFF。"""
        ent = FakeClimate({}, optimistic_on=False, mode="off", until=_stale())
        assert ent.hvac_mode == _HVACMode.OFF

    def test_fresh_off_beats_vss_on(self):
        """TTL 内 VSS 还没追上，乐观关闭优先（这一条不能因本轮改动退化）。"""
        ent = FakeClimate(_vss(on="1", inside=30, target=24),
                          optimistic_on=False, mode="off", until=_fresh())
        assert ent.hvac_mode == _HVACMode.OFF

    def test_fresh_off_clears_after_expiry(self):
        """同一实体：TTL 过期后立刻改判，不需要等用户再发一次命令。"""
        ent = FakeClimate(_vss(on="1", inside=30, target=24),
                          optimistic_on=False, mode="off", until=_fresh())
        assert ent.hvac_mode == _HVACMode.OFF
        ent._optimistic_until = _stale()
        assert ent.hvac_mode == _HVACMode.COOL

    def test_no_optimistic_mode_inferred_heat(self):
        ent = FakeClimate(_vss(on="1", inside=18, target=26))
        assert ent.hvac_mode == _HVACMode.HEAT

    def test_no_optimistic_car_off(self):
        ent = FakeClimate(_vss(on="0"))
        assert ent.hvac_mode == _HVACMode.OFF

    def test_fresh_optimistic_mode_wins(self):
        ent = FakeClimate(_vss(on="1", inside=30, target=24),
                          optimistic_on=True, mode="heat", until=_fresh())
        assert ent.hvac_mode == _HVACMode.HEAT

    def test_word_form_ac_on_is_running(self):
        """ac_on 的词形态仍由 `_ac_running` 归一（第 37 轮口径不变）。"""
        ent = FakeClimate(_vss(on="ON"))
        assert ent.hvac_mode != _HVACMode.OFF


# ---------- ③ `async_set_temperature` 不再静默不下发 ----------

def _run_set_temp(ent, temp):
    asyncio.run(ent.async_set_temperature(**{ATTR_TEMPERATURE: temp}))


class TestSetTemperatureAfterTTL:
    def test_stale_off_sends_command_when_car_on(self):
        """★ 空调其实在运行（VSS 说开）时调温必须真下发，而不是只改 UI。"""
        ent = FakeClimate(_vss(on="1", inside=30, target=24),
                          optimistic_on=False, mode="off", until=_stale())
        _run_set_temp(ent, 24)
        assert ent.sent, "过期乐观关闭让调温命令整条被吞（点了没反应）"
        assert ent.sent[0][1] == 24.0
        assert ent._optimistic_on is True

    def test_fresh_off_keeps_command_back(self):
        """TTL 内仍按设计「只记温度、等开机时一起下发」。"""
        ent = FakeClimate(_vss(on="1", inside=30, target=24),
                          optimistic_on=False, mode="off", until=_fresh())
        _run_set_temp(ent, 24)
        assert not ent.sent
        assert ent._optimistic_temp == 24.0
        assert ent.writes >= 1

    def test_car_off_keeps_command_back(self):
        ent = FakeClimate(_vss(on="0"), optimistic_on=None, until=0.0)
        _run_set_temp(ent, 24)
        assert not ent.sent
        assert ent._optimistic_temp == 24.0

    def test_sets_optimistic_temp_on_send(self):
        ent = FakeClimate(_vss(on="1"), optimistic_on=None, until=0.0)
        _run_set_temp(ent, 24)
        assert ent.sent and ent._optimistic_temp == 24.0

    def test_clamps_high(self):
        ent = FakeClimate(_vss(on="1"), optimistic_on=None, until=0.0)
        _run_set_temp(ent, 35)
        assert ent.sent[0][1] == float(CONSTS["MAX_TEMP"])

    def test_clamps_low(self):
        ent = FakeClimate(_vss(on="1"), optimistic_on=None, until=0.0)
        _run_set_temp(ent, 5)
        assert ent.sent[0][1] == float(CONSTS["MIN_TEMP"])

    def test_none_temp_is_noop(self):
        ent = FakeClimate(_vss(on="1"), optimistic_on=None, until=0.0)
        _run_set_temp(ent, None)
        assert not ent.sent and ent._optimistic_temp is None

    def test_settemp_does_not_extend_expired_off(self):
        """★ `_optimistic_until` 是共享时间戳：先结算再刷新才不会续命。"""
        ent = FakeClimate(_vss(on="1", inside=30, target=24),
                          optimistic_on=False, mode="off", until=_stale())
        _run_set_temp(ent, 26)
        assert ent.sent, "刷新时间戳把早已过期的乐观关闭续命了"
        # 续命的具体表现：hvac_mode 仍报 off
        assert ent.hvac_mode != _HVACMode.OFF


# ---------- ④ 源码级守卫（防止退回原写法） ----------

_HVAC_BODY = ast.unparse(_method(_CLS, "hvac_mode"))
_SETTEMP_BODY = ast.unparse(_method(_CLS, "async_set_temperature"))


class TestSourceGuards:
    def test_hvac_mode_uses_helper(self):
        assert "_optimistic_switch()" in _HVAC_BODY

    def test_hvac_mode_does_not_read_raw_flag(self):
        assert "_optimistic_on" not in _HVAC_BODY, (
            "hvac_mode 又直接读裸乐观值了 —— 一旦置 False 就永久卡在 off")

    def test_file_has_no_raw_off_shortcut(self):
        """注释/文档串里提到旧写法不算 —— 按 token 流比对（第 37 轮同口径）。"""
        import io
        import tokenize

        skip = {tokenize.COMMENT, tokenize.NL, tokenize.NEWLINE,
                tokenize.INDENT, tokenize.DEDENT, tokenize.ENCODING}
        toks = [t.string for t in tokenize.generate_tokens(io.StringIO(SRC).readline)
                if t.type not in skip and t.type != tokenize.STRING]
        hits = [i for i in range(len(toks) - 3)
                if toks[i] == "_optimistic_on"
                and toks[i + 1] == "is"
                and toks[i + 2] in ("False", "not")]
        assert hits == [], f"仍有裸 `_optimistic_on is False` 判定（token #{hits}）"

    def test_optimistic_switch_checks_ttl(self):
        assert re.search(r"_t\.monotonic\(\)\s*<\s*self\._optimistic_until",
                         _SWITCH_BODY), "_optimistic_switch 没有 TTL 检查"

    def test_optimistic_switch_clears_both_fields(self):
        assert "self._optimistic_on = None" in _SWITCH_BODY
        assert "self._optimistic_mode = None" in _SWITCH_BODY

    def test_settemp_settles_helper_before_touching_timestamp(self):
        body = _SETTEMP_BODY
        i_helper = body.index("_optimistic_switch()")
        i_temp = body.index("self._optimistic_temp = temp")
        i_until = body.index("self._optimistic_until =")
        assert i_helper < i_temp and i_helper < i_until, (
            "必须先结算乐观开关再写 _optimistic_temp / _optimistic_until")

    def test_settemp_does_not_read_raw_flag(self):
        assert "_optimistic_on is False" not in _SETTEMP_BODY

    def test_ttl_constant_unchanged_range(self):
        """TTL 仍覆盖 1.5~5 个 60s 轮询周期（与 test_optimistic 同口径）。"""
        assert 90 <= CONSTS["OPTIMISTIC_TTL"] <= 300


# ---------- ⑤ 与既有桩的兼容性 ----------

@pytest.mark.parametrize("attr", ["_optimistic_on", "_optimistic_mode",
                                  "_optimistic_temp", "_optimistic_until"])
def test_init_still_declares_fields(attr):
    """`__init__` 的四个字段不能改名 —— 多个既有测试桩按名字赋值。"""
    init = ast.unparse(_method(_CLS, "__init__"))
    assert re.search(rf"self\.{attr}\s*:[^=\n]+=\s*\S", init), (
        f"__init__ 里没有 `self.{attr}: ... = 默认值` 声明")
