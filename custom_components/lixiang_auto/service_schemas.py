"""服务参数 schema —— 在 HA 收到调用时先做类型/必填校验。

★ 为什么要它（架构层面，不是功能）：
  14 个服务此前都没有 ``schema=``，HA 完全不做校验 —— 字段名拼错
  （``vin`` 写成 ``vni``）或类型不对（``year: "2026年"``）时不会报错，
  而是一路传到业务代码里变成难懂的异常，或者被静默忽略成默认值。

★ 两条设计约束（都是为了「升级不破坏现有脚本」）：
  1. ``extra=vol.ALLOW_EXTRA``：文档里没有的键一律放行。老脚本/老教程里
     可能带着历史字段，加 schema 不能把它们变成硬错误。
  2. 类型尽量宽：这些服务主要给自动化/模板调用，数字常被写成字符串
     （``"9"``），所以用 ``Coerce`` 转换而不是死卡类型。

必填项严格对齐 ``services.yaml`` 里的 ``required: true`` —— 那是已经对外
声明的契约（HA 表单也按它渲染）。若你的脚本省了这些字段，现在会直接报
「缺少必填字段」，而不是跑一趟返回空结果。
"""
from __future__ import annotations

import voluptuous as vol

from homeassistant.helpers import config_validation as cv

#: 字符串类参数（vin / 日期 / 年月）：数字会自动转字符串，None 不允许
_STR = cv.string

#: 宽松的「任意 JSON」参数（conditions / actions / angles）
_ANY_JSON = vol.Any(list, dict, str)

#: 布尔参数：接受 true/false、"true"/"false"、0/1
_BOOL = cv.boolean

#: 可选 VIN：多车时指定目标车辆，留空表示全部条目
_OPT_VIN = vol.Optional("vin")


def _schema(fields: dict) -> vol.Schema:
    return vol.Schema(fields, extra=vol.ALLOW_EXTRA)


#: 服务名 → schema。未列出的服务不加校验（保持原行为）。
SERVICE_SCHEMAS: dict[str, vol.Schema] = {
    "refresh": _schema({_OPT_VIN: _STR}),
    "wakeup": _schema({_OPT_VIN: _STR}),
    "dump_ability": _schema({_OPT_VIN: _STR}),
    "dump_realtime_state": _schema({_OPT_VIN: _STR}),
    "probe_send_command": _schema({vol.Optional("entry_id"): _STR}),
    "get_travel": _schema({
        _OPT_VIN: _STR,
        vol.Optional("year"): vol.All(vol.Coerce(int), vol.Range(min=2019, max=2100)),
        vol.Optional("month"): vol.All(vol.Coerce(int), vol.Range(min=1, max=12)),
        vol.Optional("start_date"): _STR,
        vol.Optional("end_date"): _STR,
    }),
    "get_charge": _schema({
        _OPT_VIN: _STR,
        vol.Optional("dt"): _STR,
        vol.Optional("charging_type"): vol.All(
            vol.Coerce(int), vol.Range(min=0, max=4)),
    }),
    "get_sentinel_videos": _schema({
        _OPT_VIN: _STR,
        vol.Optional("limit"): vol.All(vol.Coerce(int), vol.Range(min=1, max=100)),
    }),
    "get_file_urls": _schema({
        vol.Required("file_keys"): vol.Any(str, list),
        _OPT_VIN: _STR,
    }),
    "get_svm_photo": _schema({
        _OPT_VIN: _STR,
        vol.Optional("time"): _STR,
        vol.Optional("angles"): _ANY_JSON,
        # ★ 未写进 services.yaml，但处理函数读它（car_type 用于按车型取模板）
        vol.Optional("car_type"): _STR,
    }),
    "get_tasks": _schema({_OPT_VIN: _STR}),
    "create_task": _schema({
        _OPT_VIN: _STR,
        vol.Required("name"): _STR,
        vol.Required("actions"): _ANY_JSON,
        vol.Optional("conditions"): _ANY_JSON,
        vol.Optional("automate"): _BOOL,
        vol.Optional("voice_execute"): _BOOL,
        vol.Optional("run_once"): _BOOL,
        vol.Optional("enabled"): _BOOL,
    }),
    "update_task": _schema({
        _OPT_VIN: _STR,
        vol.Required("config_id"): _STR,
        vol.Optional("name"): _STR,
        vol.Optional("conditions"): _ANY_JSON,
        vol.Optional("actions"): _ANY_JSON,
        vol.Optional("automate"): _BOOL,
        vol.Optional("voice_execute"): _BOOL,
        vol.Optional("run_once"): _BOOL,
        vol.Optional("enabled"): _BOOL,
    }),
    "delete_task": _schema({
        _OPT_VIN: _STR,
        vol.Required("config_id"): _STR,
    }),
}


__all__ = ["SERVICE_SCHEMAS"]