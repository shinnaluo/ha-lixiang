"""VSS / JSON 里「标志位 / 数值代号」原始值的归一 —— 平台之间共用的纯函数（无 HA 依赖）.

为什么单独成模块：
  这类值（`DefrostModeStatus`、`FOffStatus`、`isLock`、定位的 `v`…）在服务端
  一律以**字符串**回来（"0"/"1"/"2"，偶发小数形态 "0.0"），布尔量也可能是
  "true"/"false"。任何直接 `bool(val)` 的判定都是「非空即真」——"0.0" /
  "false" / "off" 全被读成「开启」。
  自检第 14 轮先在 `binary_sensor.is_on` 收口（`coerce_flag_number`），
  第 16 轮在 `device_tracker` 收口（`_as_flag`）；第 32 轮发现 `climate`
  的 `defrost` 属性仍在 `bool(defrost)`，于是把归一表提出来共用，
  避免同一套语义出现第三份实现。
  第 39 轮把同一类「小数形态」问题扩到 Hpcm 的**平台代号**（`normalize_code`）：
  整车配置里的 `hmi_platform` 会出现 `"1.0"` / `1.0` 这类形态，而原先只有
  `li_api._platform_from_vss` 一处做了归一，`VehicleHpcm.hmi_platform` 与
  `frunk_polarity.frunk_is_closed` 都拿原始串去比 `"1"`。
"""

from __future__ import annotations

import time
from datetime import datetime

_TRUE_WORDS = frozenset({"true", "on", "yes", "open", "opened"})
_FALSE_WORDS = frozenset({"false", "off", "no", "closed", "close", ""})


def coerce_flag_number(val: object) -> int | None:
    """把标志位的原始值归一成整数；认不出的返回 None。

    接受的形态：
      · 布尔                True→1 / False→0
      · 整数/浮点            1 → 1，0.0 → 0（浮点截断，故意不做四舍五入：
                            3.9 这类异常值语义上仍属「非 0」）
      · 数字字符串          "2" → 2，" 1 " → 1
      · 小数形态字符串      "0.0" → 0，"2.0" → 2（旧实现会落到 bool() → True）
      · 真值词              true/on/yes/open/opened → 1
                            false/off/no/closed/close/空串 → 0
      · 其他（含 None、中文状态串、NaN）→ None（让调用方显示 unknown，
                            而不是凭「非空即真」猜一个开启）
    """
    if isinstance(val, bool):
        return 1 if val else 0
    if isinstance(val, (int, float)):
        try:
            return int(val)
        except (ValueError, OverflowError):   # NaN / inf
            return None
    if isinstance(val, str):
        text = val.strip()
        low = text.lower()
        if low in _TRUE_WORDS:
            return 1
        if low in _FALSE_WORDS:
            return 0
        try:
            return int(text)
        except ValueError:
            pass
        try:
            return int(float(text))
        except (ValueError, OverflowError):
            return None
    return None


def as_flag(val: object) -> bool | None:
    """`coerce_flag_number` 的布尔版：None 表示「认不出，别猜」。"""
    n = coerce_flag_number(val)
    return None if n is None else n != 0


def normalize_code(val: object) -> str:
    """把「数值代号」的原始值归一成十进制整数字符串；认不出的返回 ""。

    ★ 2026-12-26（自检第 39 轮）：Hpcm（`Vehicle.HU.Diag.Hpcm`）里同一个 JSON
      有的字段是字符串 `"6"`、有的是 JSON 数字（`json.loads` 之后变成 int/float）。
      `_platform_from_vss` 早在 2026-12-23 就为 `"6.0"` 加过容错，但这份归一
      只留在 li_api 一处 —— `VehicleHpcm.hmi_platform` 与
      `frunk_polarity.frunk_is_closed` 都拿**原始串**去比 `"1"`，于是
      `"1.0"` 的 8797 车被当成非 8797（前备箱状态极性走旧映射 → 开着的
      箱盖显示「已关闭」；诊断里的 SS3/SS4 也报反）。这里提成唯一实现。

    接受的形态：
      · 整数/小数         6 → "6"，6.0 → "6"（`"6.0"` 的 JSON 数字形态）
      · 数字字符串        "6" / " 6 " / "6.0" → "6"
      · 其他（None、bool、负号、指数 "1e0"、中文串）→ ""（不猜）
    """
    if val is None or isinstance(val, bool):
        return ""
    text = str(val).strip()
    if not text:
        return ""
    if text.endswith(".0") and text[:-2].isdigit():
        text = text[:-2]
    return text if text.isdigit() else ""


#: 落盘时间戳允许「略微超前」的秒数 —— 设备时钟小幅偏差可接受，更远的一律当不可信
_FUTURE_SLACK = 86400


def timestamp_seconds(val: object, now: float | None = None) -> float | None:
    """把落盘缓存里的 `saved_at` 归一成 Unix 秒；不可信 / 认不出返回 None。

    ★ 2026-12-27（自检第 54 轮）：`task_dict.is_stale` / `describe` 与
      `vehicle_role.load_cached_vehicle` 三处都用
      `isinstance(ts, (int, float))` 判「有没有时间戳」，然后直接 `time.time() - ts`：

        · `NaN`（`json.load` 认 `NaN` 字面量）→ `isinstance` 通过，而
          `time.time() - nan > 7*86400` 恒为 **False** ⇒ 缓存**永不刷新**
          （任务字典冻结在坏文件那一版；车辆信息永久命中，换绑/换车后仍用旧 VIN）；
        · `describe` 里 `time.localtime(nan)` 直接抛 ValueError（卡片接口 500、
          诊断摘要变「未知」）；
        · 毫秒形态（`1735678901xxx`）或时钟跳到未来的 `saved_at` → 差值恒为负
          ⇒ 同样永不刷新，`localtime` 还可能 year out of range；
        · `bool`（`True` 是 int 子集）→ 1970-01-01，等于「有 56 年历史的时间戳」；
        · 字符串 `"1735678901"` → `isinstance` 不认，`describe` 报「未知」
          而其实时间是可读的。

    语义（与 is_stale 的注释「无时间戳按陈旧处理 → 宁可多拉一次」一致）：
    只要不能**确信**这是个合理的 Unix 秒时间戳，就返回 None，调用方按「无时间戳」处理。

    接受的形态：
      · 整数 / 浮点       1735678901、1735678901.5
      · 数字字符串        "1735678901" / " 1735678901 " / "1735678901.0"
      · 其他（None、bool、NaN、±inf、≤0、空串、非数字串、超过 now+1 天的未来值）→ None
    """
    if val is None or isinstance(val, bool):
        return None
    if isinstance(val, (int, float)):
        num = float(val)
    elif isinstance(val, str):
        text = val.strip()
        if not text:
            return None
        try:
            num = float(text)
        except (ValueError, OverflowError):
            return None
    else:
        return None
    if num != num or num in (float("inf"), float("-inf")):   # NaN / ±inf
        return None
    if num <= 0:
        return None
    ref = time.time() if now is None else float(now)
    if num > ref + _FUTURE_SLACK:
        return None
    return num


#: VSS 信号 ts 的文本形态（`li_api.poll` 取 `tsFormat[:19]`，实测 "2026-09-23 20:15:32"）
_TS_TEXT_FORMAT = "%Y-%m-%d %H:%M:%S"
#: 秒级 epoch 要到 5138 年才到 1e11，因此超过这个量级一律按毫秒处理
_EPOCH_MS_THRESHOLD = 1e11


def signal_seconds(val: object) -> float | None:
    """VSS 信号 `ts` 归一成可比较的 Unix 秒；占位值 / 认不出返回 None。

    ★ 2026-12-27（自检第 61 轮）：`climate._confirm_ac_switch` 判「回读是否更新」
      用的是**原始串比较** `timestamp > before_ts`：

        · X 系 ts 是本地时间文本 `"2026-09-23 20:15:32"`（`li_api.poll` 取
          `tsFormat[:19]`）—— 同形态下字典序恰好等于时间序，能用，但没有任何校验；
        · M 系（`real-time-state`）ts 是 `str(timestamp)`，即 **epoch 数字串**，
          秒级 / 毫秒级都可能出现 —— 位数一变，字典序就完全不等于时间序：
          `"1735678800000" > "1735678800"` 恒真，哪怕两者是**同一时刻**；
        · `"0"`（服务端从未上报该信号）是**真值字符串**，`not before_ts` 拦不住它，
          于是「发前状态来自从未上报的信号」也能当可信基线去确认成功；
        · 同一辆车的 ts 形态还可能前后不一致（文本帧 + 数字兜底），直接不可比。

    归一规则（只做「能不能比、怎么比」，不做「合不合理」的未来值判定 ——
    对比两端同源，时钟偏差会同时作用在两边）：
      · int / float / 数字串：秒级原样、≥ `_EPOCH_MS_THRESHOLD` 的按毫秒除以 1000
      · 本地时间文本 `%Y-%m-%d %H:%M:%S`（可带小数秒，ISO 的 "T" 分隔也认）
      · None、bool、NaN、±inf、≤0（含 `"0"`）、空串、非时间串 → None
    """
    if val is None or isinstance(val, bool):
        return None
    num: float | None = None
    if isinstance(val, (int, float)):
        num = float(val)
    elif isinstance(val, str):
        text = val.strip()
        if not text:
            return None
        try:
            num = float(text)
        except (ValueError, OverflowError):
            num = None
    else:
        return None
    if num is None:
        # 非数字串 → 按本地时间文本解析（服务端 tsFormat / 测试里也常见 "T" 分隔）
        dt = _text_datetime(val)
        return None if dt is None else dt.timestamp()
    if num != num or num in (float("inf"), float("-inf")):   # NaN / ±inf
        return None
    if num <= 0:
        return None
    if num >= _EPOCH_MS_THRESHOLD:
        return num / 1000.0
    return num


def _text_datetime(val: object) -> datetime | None:
    """把本地时间文本解析成 naive `datetime`；认不出 → None.

    只认 `%Y-%m-%d %H:%M:%S`（前 19 字符，可带小数秒；ISO 的 "T" 分隔也认）——
    服务端 `tsFormat` 就是这个形态。
    """
    text = str(val).strip()
    try:
        return datetime.strptime(text[:19].replace("T", " "), _TS_TEXT_FORMAT)
    except (ValueError, TypeError):
        return None


def age_seconds(val: object, *, now: float | None = None) -> float | None:
    """信号 `ts` → 距今秒数（给「数据年龄」一类人读属性用）；认不出 → None.

    ★ 2026-12-27（自检第 62 轮）：`sensor._signal_age` 自己硬解析
      `strptime(t[:19], "%Y-%m-%d %H:%M:%S")`，于是：

        · M 系（理想 ONE）的 `real-time-state` ts 是 **epoch 数字串**
          （`m01_state.map_realtime_state` 取 `str(timestamp)`）→ 解析必失败
          ⇒ 整辆车的「数据年龄」属性**从来没出现过**（静默缺失，用户无法判断
          数据新不新鲜）；
        · 带 ISO "T" 分隔或带小数秒的时间文本同样解析失败 → 一起缺失；
        · 毫秒级 epoch 还会被当成「1970 年以前的超远过去」一类错误结果。

    形态识别与 `signal_seconds` 同源（复用 `_text_datetime`），但**减法基准**
    必须分两条路：

      · 数字 / epoch 数字串 → 与 Unix 秒基准（`now`，默认 `time.time()`）相减；
      · 本地时间文本 → 与**本机挂钟**（`datetime.now()`）相减。服务端 ts 是
        北京时间文本，而 HA 常跑在 UTC 容器里（`TZ=UTC`）；若先
        `dt.timestamp()` 再减 `time.time()`，会整体偏一个时区（-8 小时 ⇒
        永远显示「刚刚」），所以文本路径不能用 epoch 换算。

    接受的形态与返回值：
      · 文本 / 数字 / 毫秒数字 → 距今秒数（未来 → 负数，由调用方显示「刚刚」）
      · None、bool、NaN、±inf、≤0（含 `"0"`）、空串、非时间串 → None
    """
    if val is None or isinstance(val, bool):
        return None
    if isinstance(val, str):
        dt = _text_datetime(val)
        if dt is not None:
            if now is None:
                base_dt = datetime.now()
            else:
                try:
                    base_dt = datetime.fromtimestamp(float(now))
                except (ValueError, OSError, OverflowError):
                    return None
            return (base_dt - dt).total_seconds()
    secs = signal_seconds(val)
    if secs is None:
        return None
    base = time.time() if now is None else float(now)
    return base - secs
