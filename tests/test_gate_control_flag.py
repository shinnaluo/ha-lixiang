"""车控门禁「是否允许控制」判定测试（2026-12-26 自检第 34 轮新增）

★ 背景：`enable_control=False` 是用户唯一的「远程控制刹车」。这条判定
  原来有两份实现（`gate._enabled` 与 `entity_helper.control_enabled`），
  两份都是 `bool(options.get("enable_control", True))`：

  ① 「非空即真」：options 里存字符串 `"false"` / `"0"` / `"off"`（YAML 导入、
     手改 .storage、旧版本迁移残留都可能出现）时 `bool("false") == True`
     → 用户以为关掉了远程控制，实际每个写操作照旧下发。
  ② `gate._enabled` 的回退分支读 `hass.data[DOMAIN][eid].get("entry")`，
     而这个 dict 里根本没有 "entry" 键（只有 coordinator/client/li_api/
     features/vehicle_config/ability/vehicle_relation）
     → 回退永远拿不到条目，等价于静默放行。

★ 本文件守卫的不变量：

  ① `control_enabled` 认字符串形态的假值（false/0/off/no）为「关」
  ② 认不出的值（None / 中文串）落回默认（True）—— 与改动前口径一致
  ③ `gate._enabled` 与 `control_enabled` 是同一条判定，不各算各的
  ④ coordinator 缺 `_entry` 时，回退链路能真的取到条目（不是 fail-open）
  ⑤ `require_control` 在关闭时抛 ControlDisabledError、开启时放行

★ 为什么用真实执行：`_enabled` 的返回值直接决定写不下发，纯源码断言看不出
  「回退取不到条目」这种逻辑洞。这里把 `flag_values` / `entity_helper` /
  `gate` 三个模块真 import 进来跑。
"""
from __future__ import annotations

import asyncio
import importlib.util
import io
import sys
import tokenize
import types
from pathlib import Path

import pytest

_INTEG = Path(__file__).resolve().parent.parent / "custom_components" / "lixiang_auto"


# ---------------------------------------------------------------------------
# 最小 homeassistant 桩（gate 只需要 HomeAssistantError）
# ---------------------------------------------------------------------------

def _install_ha_stubs() -> None:
    ha = types.ModuleType("homeassistant")
    sys.modules["homeassistant"] = ha
    exc = types.ModuleType("homeassistant.exceptions")

    class _HAError(Exception):
        pass

    exc.HomeAssistantError = _HAError
    sys.modules["homeassistant.exceptions"] = exc


def _load(mod_name: str):
    spec = importlib.util.spec_from_file_location(
        f"lixiang_auto.{mod_name}", _INTEG / f"{mod_name}.py"
    )
    mod = importlib.util.module_from_spec(spec)
    sys.modules[f"lixiang_auto.{mod_name}"] = mod
    spec.loader.exec_module(mod)
    return mod


@pytest.fixture(scope="module")
def mods():
    _install_ha_stubs()
    pkg = types.ModuleType("lixiang_auto")
    pkg.__path__ = [str(_INTEG)]
    sys.modules["lixiang_auto"] = pkg
    return {
        "flag_values": _load("flag_values"),
        "entity_helper": _load("entity_helper"),
        "gate": _load("gate"),
        "li_api": _load("li_api"),
    }


# ---------------------------------------------------------------------------
# 桩
# ---------------------------------------------------------------------------

def _entry(options):
    """ConfigEntry 桩（只需要 options）。"""
    return types.SimpleNamespace(options=options, entry_id="e1", data={})


def _coord(entry=None, with_attr=True):
    coord = types.SimpleNamespace(name="coord")
    if with_attr:
        coord._entry = entry
    return coord


class _FakeConfigEntries:
    def __init__(self, mapping):
        self._mapping = mapping
        self.calls = []

    def async_get_entry(self, entry_id):
        self.calls.append(entry_id)
        return self._mapping.get(entry_id)


class _FakeHass:
    def __init__(self, buckets, entries):
        self.data = {"lixiang_auto": buckets}
        self.config_entries = _FakeConfigEntries(entries)


# ---------------------------------------------------------------------------
# ① / ② control_enabled：字符串形态的假值
# ---------------------------------------------------------------------------

@pytest.mark.parametrize("raw", [False, 0, "0", "0.0", "false", "False", "off", "no", "closed", "close"])
def test_control_enabled_reads_falsey_strings_as_disabled(mods, raw):
    assert mods["entity_helper"].control_enabled(_entry({"enable_control": raw})) is False


@pytest.mark.parametrize("raw", [True, 1, "1", "1.0", "true", "True", "on", "yes", "open"])
def test_control_enabled_reads_truthy_strings_as_enabled(mods, raw):
    assert mods["entity_helper"].control_enabled(_entry({"enable_control": raw})) is True


@pytest.mark.parametrize("options", [{}, None, {"enable_control": None},
                                   {"enable_control": "未知"}, {"enable_control": "远程关闭"}])
def test_control_enabled_unknown_falls_back_to_default(mods, options):
    """认不出的值落回默认（True），不得凭「非空即真」猜。"""
    assert mods["entity_helper"].control_enabled(_entry(options)) is True


def test_control_enabled_tolerates_non_mapping_options(mods):
    """options 不是 Mapping（None / 字符串）→ 走默认，不抛。"""
    assert mods["entity_helper"].control_enabled(_entry("oops")) is True
    assert mods["entity_helper"].control_enabled(_entry(None)) is True


# ---------------------------------------------------------------------------
# ③ / ④ gate._enabled：与 control_enabled 同源 + 回退真的能取到条目
# ---------------------------------------------------------------------------

@pytest.mark.parametrize("raw,expected", [(False, False), ("false", False), ("0", False),
                                         (True, True), ("true", True), ({}, True)])
def test_gate_enabled_matches_control_enabled(mods, raw, expected):
    entry = _entry(raw if isinstance(raw, dict) else {"enable_control": raw})
    coord = _coord(entry)
    ent = types.SimpleNamespace(coordinator=coord)
    assert mods["gate"]._enabled(ent) is expected
    assert mods["gate"]._enabled(ent) is mods["entity_helper"].control_enabled(entry)


def test_gate_fallback_resolves_entry_from_hass_data(mods):
    """coordinator 没带 _entry 时，回退必须真的取到条目（旧实现取不到 → fail-open）。"""
    entry = _entry({"enable_control": False})
    coord = _coord(with_attr=False)          # 没有 _entry
    hass = _FakeHass({"e1": {"coordinator": coord, "li_api": object()}}, {"e1": entry})
    ent = types.SimpleNamespace(coordinator=coord, hass=hass)
    assert mods["gate"]._enabled(ent) is False
    assert hass.config_entries.calls == ["e1"]


def test_gate_fallback_ignores_other_coordinators(mods):
    """hass.data 里有别的条目时不得串号。"""
    entry = _entry({"enable_control": False})
    mine = _coord(with_attr=False)
    other = types.SimpleNamespace(name="other")
    hass = _FakeHass(
        {"e1": {"coordinator": other}, "e2": {"coordinator": mine}},
        {"e1": _entry({}), "e2": entry},
    )
    ent = types.SimpleNamespace(coordinator=mine, hass=hass)
    assert mods["gate"]._enabled(ent) is False


def test_gate_fallback_without_hass_keeps_default(mods):
    coord = _coord(with_attr=False)
    ent = types.SimpleNamespace(coordinator=coord)
    assert mods["gate"]._enabled(ent) is True


def test_gate_fallback_survives_dead_lookup(mods):
    """hass.data[DOMAIN] 非 dict / 无 async_get_entry → 不抛，保守放行。"""
    coord = _coord(with_attr=False)
    hass = types.SimpleNamespace(data={"lixiang_auto": "broken"},
                                 config_entries=types.SimpleNamespace())
    assert mods["gate"]._enabled(types.SimpleNamespace(coordinator=coord, hass=hass)) is True


# ---------------------------------------------------------------------------
# ⑤ require_control 装饰器
# ---------------------------------------------------------------------------

class _Writable:
    async def async_write(self, *a, **k):
        return "sent"

    def __init__(self, coordinator):
        self.coordinator = coordinator


def test_require_control_blocks_when_disabled(mods):
    gate = mods["gate"]
    ent = _Writable(_coord(_entry({"enable_control": "false"})))
    fn = gate.require_control(_Writable.async_write)
    with pytest.raises(gate.ControlDisabledError):
        asyncio.run(fn(ent))


def test_require_control_allows_when_enabled(mods):
    gate = mods["gate"]
    ent = _Writable(_coord(_entry({"enable_control": True})))
    fn = gate.require_control(_Writable.async_write)
    assert asyncio.run(fn(ent)) == "sent"


# ---------------------------------------------------------------------------
# ⑥ LiMesh 写路径（真正的车内动作下发点）
# ---------------------------------------------------------------------------

class _MeshStub:
    vin = "VIN_LX"

    def __init__(self):
        self.ran = False

    def execute(self, key, data, poll, timeout, check):
        check()
        self.ran = True
        return {"operationId": "op_1"}


class _GuardStub:
    def assert_current(self, ticket):
        pass


def _api_stub(options, mesh):
    return types.SimpleNamespace(
        _mesh_entry=types.SimpleNamespace(options=options),
        _guard=_GuardStub(),
        _mesh_closed=False,
        mesh_enabled=True,
        _mesh=mesh,
        _vin=_MeshStub.vin,
    )


@pytest.mark.parametrize("options", [
    {"enable_control": "false"}, {"enable_control": "0"},
    {"enable_control": False}, {"enable_control": 0},
])
def test_mesh_command_refuses_when_control_disabled(mods, options):
    """关闭车控时，LiMesh 写路径必须在发送前拒绝（含字符串形态的「关」）。"""
    mesh = _MeshStub()
    api = mods["li_api"]
    with pytest.raises(api.LiCommandError) as excinfo:
        api.LiApiClient._mesh_command(
            _api_stub(options, mesh), "remote_central_lock_lock", {}, True, 1.0, "tk")
    assert mesh.ran is False
    assert "禁用" in str(excinfo.value)


@pytest.mark.parametrize("options", [
    {"enable_control": True}, {"enable_control": "1"}, {"enable_control": "true"}, {},
])
def test_mesh_command_sends_when_control_enabled(mods, options):
    mesh = _MeshStub()
    api = mods["li_api"]
    out = api.LiApiClient._mesh_command(
        _api_stub(options, mesh), "remote_central_lock_lock", {}, True, 1.0, "tk")
    assert mesh.ran is True
    assert out == {"operationId": "op_1"}


# ---------------------------------------------------------------------------
# ⑦ 结构守卫：判定只有一份实现
# ---------------------------------------------------------------------------

_SKIP_TOKENS = frozenset({
    tokenize.COMMENT, tokenize.NL, tokenize.NEWLINE, tokenize.INDENT,
    tokenize.DEDENT, tokenize.ENCODING,
})


def _code_tokens(name: str) -> list[str]:
    """按 token 取代码（剥掉注释、只保留真实 token 串），避免被自己的注释误伤。"""
    src = (_INTEG / f"{name}.py").read_text(encoding="utf-8")
    return [t.string for t in tokenize.generate_tokens(io.StringIO(src).readline)
            if t.type not in _SKIP_TOKENS]


def _has_window(tokens: list[str], window: list[str]) -> bool:
    n = len(window)
    return any(tokens[i:i + n] == window for i in range(len(tokens) - n + 1))


def test_gate_uses_control_enabled_and_drops_dead_fallback():
    toks = _code_tokens("gate")
    assert "control_enabled" in toks
    # 旧回退写法：在 hass.data 的桶里找根本不存在的 "entry" 键
    assert not _has_window(toks, ["d", ".", "get", "(", '"entry"'])
    assert not _has_window(toks, ["d", ".", "get", "(", "'entry'"])
    # _enabled 里不得再出现裸 bool(...) 判定（签名上的 `-> bool` 不算）
    start = next(i for i in range(len(toks) - 1)
                 if toks[i] == "def" and toks[i + 1] == "_enabled")
    end = next(i for i in range(start, len(toks) - 1)
               if toks[i] == "def" and toks[i + 1] == "require_control")
    assert not _has_window(toks[start:end], ["bool", "("])


def test_only_entity_helper_decides_enable_control():
    """`enable_control` 的判定只允许一处（config_flow 只读展示值、const 定义键名）。"""
    readers = []
    for p in sorted(_INTEG.glob("*.py")):
        if p.name in ("const.py", "config_flow.py"):
            continue
        if any(s in ("enable_control", "CONF_ENABLE_CONTROL") for s in _code_tokens(p.name[:-3])):
            readers.append(p.name)
    assert readers == ["entity_helper.py"]

