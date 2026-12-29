"""第 57 轮：服务的「返回数据」契约 —— 注册声明必须与 handler 返回值一致。

`homeassistant/core.py`（ServiceRegistry.async_call）只认注册时声明
`supports_response`：

* 声明 NONE 而 handler 有返回值 → 返回值被**直接丢掉**（HA 不做任何提示），
  服务等于「做完了但结论拿不到」；
* 声明 NONE 而调用方写了 `return_response: true` → 直接抛
  `ServiceValidationError: … does not support returning response data`。

本集成里 `lixiang_auto.probe_send_command` 就是这种：handler 返回诊断结论 dict
（「命令不存在 = 通道通了」vs「100035 = 入口就拒」），探针的全部价值都在这个
dict 里，注册时却没写 `supports_response` —— 用户在脚本里读不到，只能翻 debug
日志。其余返回数据的手都声明了 OPTIONAL，只有它漏了。

这里用一个「声明 ↔ 注解」一致性守卫把整张服务面锁住：以后新增服务若忘了声明，
或把纯副作用服务误声明成 ONLY（强制调用方必须写 return_response），都会红。
"""

import ast
from pathlib import Path
import re
import textwrap

INIT_PATH = (
    Path(__file__).resolve().parents[1]
    / "custom_components"
    / "lixiang_auto"
    / "__init__.py"
)

# handler 注解为这些类型 = 会返回数据（需要 supports_response 声明）
DATA_RETURNS = {"dict", "ServiceResponse"}


def _tree():
    with open(INIT_PATH, encoding="utf-8") as handle:
        return ast.parse(handle.read())


def _service_constants(tree):
    """模块级 ``SERVICE_X = "name"`` → {"SERVICE_X": "name"}。"""
    out = {}
    for node in tree.body:
        if isinstance(node, ast.Assign) and isinstance(node.value, ast.Constant):
            for target in node.targets:
                if isinstance(target, ast.Name) and target.id.startswith("SERVICE_"):
                    out[target.id] = node.value.value
    return out


def _registrations():
    """返回 [(service_name, handler_name, return_annotation, kwargs)]。"""
    tree = _tree()
    consts = _service_constants(tree)
    register = next(
        node for node in tree.body
        if isinstance(node, ast.FunctionDef) and node.name == "_async_register_services"
    )
    defs = (ast.FunctionDef, ast.AsyncFunctionDef)  # 服务 handler 都是 `async def`
    handlers = {
        node.name: node
        for node in ast.walk(register)
        if isinstance(node, defs) and node.name.startswith("_handle_")
    }
    found = []
    for node in ast.walk(register):
        if not (isinstance(node, ast.Call)
                and isinstance(node.func, ast.Attribute)
                and node.func.attr == "async_register"):
            continue
        if len(node.args) < 3:
            continue  # mesh_probe 等外部注册不在本函数内
        service_arg, handler_arg = node.args[1], node.args[2]
        service = consts.get(getattr(service_arg, "id", "")) or getattr(
            service_arg, "value", "?")
        handler = getattr(handler_arg, "id", "?")
        annotation = None
        node_def = handlers.get(handler)
        if node_def is not None and node_def.returns is not None:
            annotation = getattr(node_def.returns, "id", None) or ast.unparse(
                node_def.returns)
        kwargs = {kw.arg: ast.unparse(kw.value) for kw in node.keywords if kw.arg}
        found.append((service, handler, annotation, kwargs))
    return found


REGISTRATIONS = _registrations()


def test_registration_scan_is_complete():
    """守卫本身要真的扫到整张服务面（当前 14 个，少扫等于守空）。"""
    names = {service for service, *_ in REGISTRATIONS}
    assert len(names) >= 14
    # 这几个是「返回数据」的服务，必须扫到
    for expected in ("get_travel", "get_charge", "create_task", "probe_send_command"):
        assert expected in names


def test_data_handlers_declare_supports_response():
    """有返回值的 handler 必须声明 supports_response，否则结论被 HA 丢掉。"""
    missing = [
        (service, handler)
        for service, handler, annotation, kwargs in REGISTRATIONS
        if annotation in DATA_RETURNS and "supports_response" not in kwargs
    ]
    assert not missing, f"这些服务返回数据却没声明 supports_response: {missing}"


def test_side_effect_handlers_are_not_response_only():
    """`-> None` 的服务不能被声明成 ONLY（会强制调用方写 return_response）。"""
    offenders = [
        (service, handler, kwargs["supports_response"])
        for service, handler, annotation, kwargs in REGISTRATIONS
        if annotation in (None, "None")
        and kwargs.get("supports_response", "").endswith("ONLY")
    ]
    assert not offenders, f"纯副作用服务被要求返回数据: {offenders}"


def test_probe_send_command_returns_data_and_is_optional():
    """探针：handler 明确返回 dict，注册必须是 OPTIONAL（不强制 return_response）。"""
    row = next(row for row in REGISTRATIONS if row[0] == "probe_send_command")
    _service, handler, annotation, kwargs = row
    assert handler == "_handle_probe_send_command"
    assert annotation == "dict"
    assert kwargs.get("supports_response") == "SupportsResponse.OPTIONAL"


def test_probe_handler_has_real_return_paths():
    """handler 的返回值不是摆设：无可用 API 时返回 error dict，正常时返回探针结论。"""
    tree = _tree()
    register = next(
        node for node in tree.body
        if isinstance(node, ast.FunctionDef) and node.name == "_async_register_services"
    )
    func = next(
        node for node in ast.walk(register)
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))
        and node.name == "_handle_probe_send_command"
    )
    src = ast.unparse(func)
    assert 'return {' in src, "缺少「无可用 li_api」的 error 返回"
    assert "probe_send_command" in src and "async_add_executor_job" in src


def test_data_handlers_use_optional_not_only():
    """返回数据的服务一律 OPTIONAL：开发者工具/自动化里不写 return_response 也能用。"""
    offenders = [
        (service, kwargs["supports_response"])
        for service, handler, annotation, kwargs in REGISTRATIONS
        if annotation in DATA_RETURNS
        and kwargs.get("supports_response", "").endswith("ONLY")
    ]
    assert not offenders, f"这些服务被强制要求返回数据: {offenders}"


def test_every_registration_has_schema():
    """没有 schema 的服务会被 HA 原样放行 —— 字段拼错/类型不对要到业务层才炸。"""
    missing = [service for service, _h, _a, kwargs in REGISTRATIONS
               if "schema" not in kwargs]
    assert not missing, f"这些服务缺 schema: {missing}"


def test_supports_response_imported():
    """声明用的枚举必须真的从 homeassistant.core 导入（不是字符串拼的）。"""
    src = INIT_PATH.read_text(encoding="utf-8")
    assert re.search(
        r"from homeassistant\.core import [^\n]*SupportsResponse", src
    ), "SupportsResponse 未导入"
