"""「数据年龄」属性对**时间戳形态**的鲁棒性（自检第 62 轮）。

## 背景

`LiCarSensor.extra_state_attributes` 出「上报时间」时会顺带算一条「数据年龄」
（`sensor._signal_age`），让用户判断信号新不新鲜。旧实现是：

    dt = datetime.strptime(str(ts)[:19], "%Y-%m-%d %H:%M:%S")
    delta = datetime.now() - dt

只认 **X 系 VSS 的本地时间文本**（`li_api.poll` 取 `tsFormat[:19]`）：

| ts 形态 | 谁会产生 | 旧实现结果 |
| --- | --- | --- |
| `"2026-09-23 20:15:32"` | X 系 VSS | 正常 |
| `"1735678800000"`（epoch 毫秒串） | M 系 `real-time-state`（`str(timestamp)`） | 解析失败 → 「数据年龄」**整辆车上永远缺席**（静默缺失） |
| `"1735678800"`（epoch 秒串） | M 系同上（服务端偶发秒级） | 同上 |
| `"2026-09-23T20:15:32"`（ISO "T"） | 兼容形态 / 第三方脚本 | `strptime` 认不了 "T" → 同上 |
| `"2026-09-23 20:15:32.123"` | 带小数秒 | 前 19 字符能解析，暂时能用 |

而这份属性是**唯一**能看出「数据是不是停更了」的地方（`available` 与
`native_value` 逻辑刻意不因 ts 变 unknown），一缺就等于把一个故障提示吞掉。

## 修法

`flag_values` 新增 `age_seconds(val, *, now=None)`：形态识别与第 61 轮的
`signal_seconds` 同源（共用 `_text_datetime`），但**减法基准分两条路**：

  · 数字 / epoch 数字串 → `time.time() - epoch`（毫秒按 `_EPOCH_MS_THRESHOLD` 归一）
  · 本地时间文本 → `datetime.now() - dt`（**不**先转 epoch）

第二条很容易踩错：服务端 ts 是北京时间文本，HA 常跑在 `TZ=UTC` 的容器里，
`dt.timestamp() - time.time()` 会整体偏 8 小时（⇒ 永远「刚刚」）。
`sensor._signal_age` 收口到 `age_seconds`，自己只管文案。

## 测试怎么加载代码

`flag_values` 是纯 stdlib 模块，直接 import。`sensor.py` 有 HA 依赖链，按
`tests/test_maint_attrs_forms.py` 的做法切源码裸 `exec`（`def _signal_age(` →
`class LiCarSensor`）；函数里的局部 `from .flag_values import age_seconds`
在裸 exec 下会先 ImportError 再回落 `from flag_values import age_seconds`
（`tests/conftest.py` 已把集成目录 append 进 `sys.path`）。

回退 `flag_values.py`（去掉 `age_seconds`）时 `from flag_values import age_seconds`
会在**收集阶段**抛 ImportError → 整模块 error、无法计数，故下面用
`try/except ImportError` 给一个「恒返回 None」的回落桩，让用例逐个 fail。
"""

from __future__ import annotations

import ast
import re
from datetime import datetime, timedelta
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
SENSOR = ROOT / "custom_components" / "lixiang_auto" / "sensor.py"

try:   # 回退反证时给回落桩（见模块 docstring）
    from flag_values import age_seconds as _age_seconds
except ImportError:
    def _age_seconds(val: object, *, now: float | None = None) -> float | None:
        """回落桩：旧口径下没有这个助手 → 一律「认不出」。"""
        return None


AGE_SECONDS = _age_seconds


def _slice() -> str:
    src = SENSOR.read_text(encoding="utf-8")
    return src[src.index("def _signal_age("):src.index("class LiCarSensor")]


def _load() -> dict:
    ns: dict = {}
    exec(_slice(), ns)   # noqa: S102
    return ns


NS = _load()
AGE = NS.get("_signal_age")


def _require_age():
    if AGE is None:   # pragma: no cover - 只可能在源码改名时命中
        pytest.fail("sensor.py 里找不到 _signal_age（切片锚点变了？）")
    return AGE


# ───────────────────────────────────────────────────────────────────────────
# ① flag_values.age_seconds —— 形态矩阵（now 注入，结果确定）
# ───────────────────────────────────────────────────────────────────────────
NOW = 1735678800.0   # 任意固定 Unix 秒
BASE = datetime.fromtimestamp(NOW)
TEXT_300 = (BASE - timedelta(seconds=300)).strftime("%Y-%m-%d %H:%M:%S")
TEXT_300_ISO = (BASE - timedelta(seconds=300)).strftime("%Y-%m-%dT%H:%M:%S")
TEXT_300_FRAC = (BASE - timedelta(seconds=300)).strftime("%Y-%m-%d %H:%M:%S") + ".987"
TEXT_FUTURE = (BASE + timedelta(seconds=120)).strftime("%Y-%m-%d %H:%M:%S")


@pytest.mark.parametrize(("raw", "expect"), [
    # 数字形态：epoch 秒 / 毫秒 / 小数
    (int(NOW) - 300, 300.0),
    (str(int(NOW) - 300), 300.0),
    (f" {int(NOW) - 300} ", 300.0),
    (NOW - 300, 300.0),
    # 毫秒（≥ 1e11 按毫秒归一）
    (int(NOW * 1000) - 300_000, 300.0),
    (str(int(NOW * 1000) - 300_000), 300.0),
    ("1735678600123", 199.877),
    # 本地时间文本 / ISO "T" / 带小数秒
    (TEXT_300, 300.0),
    (TEXT_300_ISO, 300.0),
    (TEXT_300_FRAC, 300.0),
    # 未来 → 负数（调用方显示「刚刚」）
    (TEXT_FUTURE, -120.0),
    (int(NOW) + 120, -120.0),
])
def test_age_seconds_forms(raw, expect):
    got = AGE_SECONDS(raw, now=NOW)
    assert got is not None
    assert abs(got - expect) < 0.001, f"{raw!r} → {got!r}，期望 {expect}"


@pytest.mark.parametrize("raw", [
    None, True, False, "", "   ", "0", 0, 0.0, -5, -0.0,
    float("nan"), float("inf"), float("-inf"),
    "nan", "inf", "N/A", "--", "not-a-date", "2026-13-45 99:99:99",
])
def test_age_seconds_invalid(raw):
    assert AGE_SECONDS(raw, now=NOW) is None


def test_age_seconds_text_uses_wall_clock_not_epoch():
    """文本路径必须与本机挂钟相减 —— TZ=UTC 容器里转 epoch 会整体偏一个时区。"""
    delta = AGE_SECONDS(TEXT_300, now=NOW) - AGE_SECONDS(TEXT_300_ISO, now=NOW)
    assert abs(delta) < 0.001
    # 300 秒前 → 300，而不是 300 ± 8*3600
    assert AGE_SECONDS(TEXT_300, now=NOW) == 300.0


def test_age_seconds_default_now_is_real_clock():
    ts = str(int(datetime.now().timestamp()) - 330)
    got = AGE_SECONDS(ts)
    assert got is not None
    assert 329 <= got <= 332


# ───────────────────────────────────────────────────────────────────────────
# ② sensor._signal_age —— 真实源码切片，文案与形态
# ───────────────────────────────────────────────────────────────────────────
@pytest.mark.parametrize(("kw", "expect"), [
    ({"seconds": 45}, "45 秒前"),
    ({"minutes": 30}, "30 分钟前"),
    ({"hours": 5}, "5 小时前"),
    ({"hours": 25}, "1 天前"),
    ({"days": 40}, "1 个月前"),
    ({"days": 400}, "1 年前"),
])
def test_signal_age_x_series_text(kw, expect):
    ts = (datetime.now() - timedelta(**kw)).strftime("%Y-%m-%d %H:%M:%S")
    assert _require_age()(ts) == expect


@pytest.mark.parametrize("make_ts", [
    lambda secs: str(int(datetime.now().timestamp()) - secs),              # epoch 秒串
    lambda secs: str(int(datetime.now().timestamp() * 1000) - secs * 1000),  # epoch 毫秒串
    lambda secs: int(datetime.now().timestamp()) - secs,                    # JSON 数字
])
def test_signal_age_m_series_epoch(make_ts):
    """M 系 ts 是 epoch（秒/毫秒/数字）——旧实现这里一律 None。"""
    assert _require_age()(make_ts(330)) == "5 分钟前"


def test_signal_age_iso_and_fraction():
    age = _require_age()
    iso = (datetime.now() - timedelta(hours=25)).strftime("%Y-%m-%dT%H:%M:%S")
    assert age(iso) == "1 天前"
    frac = (datetime.now() - timedelta(minutes=30)).strftime("%Y-%m-%d %H:%M:%S") + ".5"
    assert age(frac) == "30 分钟前"


def test_signal_age_same_instant_across_forms():
    """同一时刻的文本与 epoch 必须给同一文案（否则两车口径不一致）。"""
    age = _require_age()
    text = (datetime.now() - timedelta(seconds=330)).strftime("%Y-%m-%d %H:%M:%S")
    epoch = int(datetime.now().timestamp()) - 330
    assert age(text) == age(epoch) == age(str(epoch)) == "5 分钟前"


def test_signal_age_future_is_just_now():
    future = (datetime.now() + timedelta(seconds=120)).strftime("%Y-%m-%d %H:%M:%S")
    assert _require_age()(future) == "刚刚"


@pytest.mark.parametrize("raw", [None, "", "   ", "0", 0, "N/A", "--", "not-a-date", True])
def test_signal_age_invalid(raw):
    assert _require_age()(raw) is None


# ───────────────────────────────────────────────────────────────────────────
# ③ 源码守卫 —— 防止两份实现回潮
# ───────────────────────────────────────────────────────────────────────────
def _strip_doc(tree: ast.AST) -> ast.AST:
    tree = ast.parse(ast.unparse(tree))
    first = tree.body[0] if tree.body else None
    if isinstance(first, ast.Expr) and isinstance(first.value, ast.Constant) \
            and isinstance(first.value.value, str):
        tree.body = tree.body[1:]
    return tree


def test_sensor_signal_age_has_no_own_strptime():
    """`_signal_age` 不得再自己解析时间（两份形态识别必然分叉）。"""
    tree = ast.parse(SENSOR.read_text(encoding="utf-8"))
    fn = next(
        n for n in tree.body
        if isinstance(n, ast.FunctionDef) and n.name == "_signal_age"
    )
    body = ast.unparse(_strip_doc(fn))
    assert "strptime" not in body
    assert "age_seconds" in body


def test_flag_values_single_time_text_parser():
    """`_text_datetime` 必须是全库唯一的「文本 ts → datetime」解析点。"""
    src = (ROOT / "custom_components" / "lixiang_auto" / "flag_values.py").read_text(
        encoding="utf-8",
    )
    assert "def _text_datetime(" in src
    # signal_seconds 与 age_seconds 都必须走它，而不是各自 strptime
    assert src.count("def _text_datetime(") == 1
    assert re.search(r"def signal_seconds\([\s\S]*?_text_datetime\(", src)
    assert re.search(r"def age_seconds\([\s\S]*?_text_datetime\(", src)
