"""布尔选项读法统一测试（2026-12-26 自检第 35 轮新增）

★ 背景：集成里有三个布尔选项，读法原来各写一遍，全是
  `bool(opts.get(key, default))` —— 又一次「非空即真」：

    · `enable_control`      → 车控门禁（第 34 轮已收口，本轮改为复用 option_flag）
    · `enable_task_master`  → 任务列表轮询（coordinator.py）
    · `enable_notify_poll`  → 通知轮询 60s 定时器（notify.py）

  options 里若是 YAML 导入 / 手改 `.storage` / 旧迁移留下的字符串形态
  （`"false"` / `"0"` / `"off"`），`bool("false") is True` → 用户在选项里
  明明关掉了，后台照样按原节奏请求（60s 一次的消息中心拉取、任务列表轮询）。

★ 本文件守卫的不变量：

  ① `option_flag` 认字符串形态的真/假值，两种 default 都尊重
  ② 认不出的值（None / 中文串）落回 default（与改动前口径一致）
  ③ 三个 `*_enabled(entry)` 都走 `option_flag`，不各算各的
  ④ coordinator / notify 已改为调用统一实现，源码里不再有裸 `bool(...get(...))`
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


def _load(mod_name: str):
    spec = importlib.util.spec_from_file_location(
        f"lixiang_auto.{mod_name}", _INTEG / f"{mod_name}.py"
    )
    mod = importlib.util.module_from_spec(spec)
    sys.modules[f"lixiang_auto.{mod_name}"] = mod
    spec.loader.exec_module(mod)
    return mod


@pytest.fixture(scope="module")
def helper():
    pkg = types.ModuleType("lixiang_auto")
    pkg.__path__ = [str(_INTEG)]
    sys.modules["lixiang_auto"] = pkg
    _load("flag_values")
    return _load("entity_helper")


def _entry(options):
    return types.SimpleNamespace(options=options, entry_id="e1", data={})


# ---------------------------------------------------------------------------
# ① / ② option_flag
# ---------------------------------------------------------------------------

_FALSEY = [False, 0, "0", "0.0", "false", "False", "off", "OFF", "no", "closed", "close", ""]
_TRUTHY = [True, 1, 2, -1, "1", "1.0", "true", "True", "on", "yes", "open", " 1 "]


@pytest.mark.parametrize("raw", _FALSEY)
def test_option_flag_falsey(helper, raw):
    assert helper.option_flag({}, "k", True) is True            # 键缺失 → default
    assert helper.option_flag({"k": raw}, "k", True) is False


@pytest.mark.parametrize("raw", _TRUTHY)
def test_option_flag_truthy(helper, raw):
    assert helper.option_flag({"k": raw}, "k", False) is True


@pytest.mark.parametrize("raw", [None, "未知", "远程关闭", [], {}, "N/A"])
def test_option_flag_unknown_falls_back_to_given_default(helper, raw):
    """认不出的值不得凭「非空即真」猜 —— 两个 default 都要尊重。"""
    assert helper.option_flag({"k": raw}, "k", True) is True
    assert helper.option_flag({"k": raw}, "k", False) is False


def test_option_flag_tolerates_broken_options(helper):
    assert helper.option_flag(None, "k", True) is True
    assert helper.option_flag("oops", "k", False) is False
    assert helper.option_flag(42, "k", True) is True

    class _Boom:
        def get(self, *a):
            raise RuntimeError("boom")

    assert helper.option_flag(_Boom(), "k", True) is True


# ---------------------------------------------------------------------------
# ③ 三个 *_enabled 走同一实现
# ---------------------------------------------------------------------------

@pytest.mark.parametrize("raw", _FALSEY + _TRUTHY)
def test_three_option_readers_agree_with_option_flag(helper, raw):
    opts = {"enable_control": raw, "enable_task_master": raw, "enable_notify_poll": raw}
    expected = helper.option_flag(opts, "enable_control", True)
    entry = _entry(opts)
    assert helper.control_enabled(entry) is expected
    assert helper.task_master_enabled(entry) is expected
    assert helper.notify_poll_enabled(entry) is expected


@pytest.mark.parametrize("raw", ["false", "0", "off", "no"])
def test_poll_switches_read_string_false_as_off(helper, raw):
    """三个开关里有两个直接决定后台定时器要不要起。"""
    entry = _entry({"enable_task_master": raw, "enable_notify_poll": raw})
    assert helper.task_master_enabled(entry) is False
    assert helper.notify_poll_enabled(entry) is False


def test_readers_default_to_on_when_option_absent(helper):
    entry = _entry({})
    assert helper.control_enabled(entry) is True
    assert helper.task_master_enabled(entry) is True
    assert helper.notify_poll_enabled(entry) is True
    assert helper.task_master_enabled(_entry(None)) is True
    assert helper.notify_poll_enabled(_entry(None)) is True


# ---------------------------------------------------------------------------
# ④ 源码守卫：调用点不得再自己 bool(...get(...))
# ---------------------------------------------------------------------------

_SKIP = frozenset({
    tokenize.COMMENT, tokenize.NL, tokenize.NEWLINE, tokenize.INDENT,
    tokenize.DEDENT, tokenize.ENCODING,
})


def _code_tokens(name: str) -> list[str]:
    src = (_INTEG / f"{name}.py").read_text(encoding="utf-8")
    return [t.string for t in tokenize.generate_tokens(io.StringIO(src).readline)
            if t.type not in _SKIP]


def _has_window(tokens: list[str], window: list[str]) -> bool:
    n = len(window)
    return any(tokens[i:i + n] == window for i in range(len(tokens) - n + 1))


@pytest.mark.parametrize("mod,reader", [
    ("coordinator", "task_master_enabled"),
    ("notify", "notify_poll_enabled"),
])
def test_call_sites_use_entity_helper(mod, reader):
    toks = _code_tokens(mod)
    assert reader in toks
    # 裸 bool(... get(...)) / bool((opts or {}).get(...)) 这类旧写法必须消失
    assert not _has_window(toks, ["bool", "(", ".", "get", "("])
    assert not _has_window(toks, ["bool", "(", "(", "_opts"])
    # 选项常量本身也不该再被调用点直接读
    assert "CONF_ENABLE_TASK_MASTER" not in toks
    assert "CONF_ENABLE_NOTIFY_POLL" not in toks


def test_option_flag_is_the_only_place_applying_coercion():
    """归一（coerce_flag_number）只允许出现在 option_flag 里。"""
    toks = _code_tokens("entity_helper")
    assert toks.count("coerce_flag_number") == 2   # import 名 + option_flag 里调用一次
