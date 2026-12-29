"""响应码 / 成功标志的形态归一（LiMesh 与签名通道共用，只依赖标准库）。

★ 2026-12-27（自检第 60 轮）：同一个「响应顶层 `code` 是否成功」的问题在
  `li_api`（第 59 轮）、`limesh/client` 回执（第 56 轮）之外还有三处各写一套，
  且全部拿**原始值**比较：

    · `limesh/gns.py`     —— `type(code) is not int or code != 0`（网关发现）
    · `limesh/official.py` —— `str(body.get("code")) != "0"`（IoT2 KMS 授权）
    · `key_suite.py`      —— `j.get("code") != 0`（签名身份派生）

  服务端同族接口已实证会回字符串 `"0"`、JSON 浮点 `0.0`（第 56/58/59 轮）。
  `"0"` 与 `0.0` 在 `type(...) is not int` / `!= 0` / `!= "0"` 下分别是失败：

    · gns   —— 网关发现静默回落默认/缓存地址（`source` 变 `default`，不报错）；
    · KMS   —— 授权被判「IoT2 KMS 拒绝授权 (code=0.0)」，改配手机登录直接失败；
    · keySuite —— 身份派生抛 `IdentityDeriveError: keySuite code=0`，集成起不来。

  本模块是这三处（以及 `limesh/client` 回执）唯一的形态归一实现。
  ⚠ 不放进 `flag_values.py`：`limesh` 要能独立导入（测试里 `from limesh import
  client`），而 `key_suite.py` 的测试把它挂在桩包下加载 —— 只有 `limesh` 内部
  的、纯标准库的模块才同时可用；跨包相对导入两处都会断。
"""

from __future__ import annotations

import math

#: 顶层 `code` 的成功码（业务码，不是 HTTP 状态码）。
OK_CODES: tuple[str, ...] = ("0",)


def code_int(value: object) -> int | None:
    """业务码归一成整数：``0`` / ``0.0`` / ``"0.0"`` / ``" 0 "`` → ``0``；认不出 → ``None``。

    ★ 2026-12-27：服务端数值字段会以 ``1.0``（JSON 浮点）或 ``"0.0"``（字符串）
    形态回来（本 fork 第 39/45/47/49 轮已在 Hpcm / 门锁 / 冰箱 / 预约时段上实证
    同一现象），执行码同样如此。原来 ``str(code) == "0"`` 遇 ``0.0`` 直接落空，
    成功回执被当「车辆执行失败」；``3029.0`` 也被当失败而不是「进行中」。
    这里只做码归一，认不出的码原样交回调用方按失败处理，不猜成功。
    """
    if isinstance(value, bool) or value is None:
        return None
    if isinstance(value, (int, float)):
        try:
            number = float(value)
        except (TypeError, ValueError):
            return None
        if not number.is_integer():  # NaN/inf/小数码：不是码
            return None
        return int(number)
    text = str(value).strip()
    sign = ""
    if text[:1] in ("+", "-"):
        sign, text = text[0], text[1:]
    if "." in text:
        whole, _, frac = text.partition(".")
        # 只认「小数部分全零」的形态（0.000 / 3029.0）；1.5 这类不是码
        if not whole.isdigit() or not frac or set(frac) != {"0"}:
            return None
        text = whole
    if not text.isdigit():
        return None
    return int(f"{sign}{text}" or "0")


def flag_state(value: object) -> bool | None:
    """回执 / 响应里的布尔表态：True / False / None（没上报或认不出）。

    只认能确信的表态（JSON bool、0/1、真/假词），其余交给调用方按「未知」处理
    —— 与 ``flag_values.coerce_flag_number`` 同口径，但 limesh 要能独立导入
    （测试里 ``from limesh import client``），语义相同的几行不引入反向依赖。
    """
    if isinstance(value, bool):
        return value
    if value is None:
        return None
    if isinstance(value, (int, float)):
        try:
            number = float(value)
        except (TypeError, ValueError):
            return None
        return None if math.isnan(number) else number != 0  # NaN → 未知
    text = str(value).strip().lower()
    if text in ("true", "1", "on", "yes", "open"):
        return True
    if text in ("false", "0", "off", "no", "closed", "close"):
        return False
    return None


def code_is_ok(value: object, *, allow_missing: bool = True) -> bool:
    """响应顶层 ``code`` 是否表示成功（非 li_api 通道的唯一判定入口）。

    ``allow_missing=True``（默认）表示「响应里没有 code 字段」按成功 —— 老接口
    有的直接回 ``data``；要求 code 必须存在的调用点（网关发现 / KMS 授权 /
    签名派生，缺了就无法确认结果）显式传 ``False``。
    """
    if value is None:
        return bool(allow_missing)
    code = code_int(value)   # 只归一形态，不把 "SUCCESS" 这类词读成成功
    return code is not None and str(code) in OK_CODES
