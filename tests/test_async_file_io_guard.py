"""async 路径里的同步文件 IO —— 全库守卫 + 第 63 轮的三处修正。

## 背景（自检第 63 轮）

第 29 轮只给 `__init__._handle_*` 服务处理函数加了「顶层不许同步文件 IO」的
守卫，第 62 轮之后按同样口径把**整个集成**扫一遍，还剩三处真在事件循环里
做磁盘操作的地方：

| 位置 | 操作 | 触发频率 | 后果 |
| --- | --- | --- | --- |
| `auth_web._load_login_html`（被 `LiXiangLoginView.get` 直接调用） | `open()+read()` 整个 HTML 模板 | **每一次**打开登录辅助页 | HA 记 `Detected blocking call to open inside the event loop`；磁盘慢时连带卡住实体轮询/自动化/前端请求 |
| `car_image._async_download` | `dest.parent.mkdir(...)` 在 aiohttp 响应循环里；`except` 里 `tmp.exists()/tmp.unlink()` | 每次缓存未命中下载车模图 | 同上（首装/清缓存后是连续多次） |
| `__init__._async_register_frontend` | `_car_dir.mkdir(...)` | 每次集成 setup | 一次性，但同样会在日志里留 blocking call |

另外 `LiXiangAssetVersionView.get` 直接调用 `_integration_version()`（同步读
manifest.json）—— 结果虽有缓存，但**首次**请求仍会在循环里 open 一次。

## 修法

  · `auth_web`：模板进程内只读一次（`_TEMPLATE` 缓存），视图用
    `await hass.async_add_executor_job(_load_login_html)`；读盘失败 → 500 页面。
  · `car_image`：`mkdir` 并进 executor 里的 `_write`，`except` 清理走
    executor 里的 `_remove_tmp`。
  · `__init__`：`mkdir` 与 manifest 读都扔进 executor。

## 守卫口径

  · **直接调用**：任何 `async def` 顶层（不下钻嵌套函数体）不得出现
    `open()` / `read_text` / `write_text` / `mkdir` / `unlink` / `rename` 等。
    `replace` 故意不进黑名单（`str.replace` 会误报）。
  · **一跳调用**：同模块里「含同步文件 IO 的同步函数」不得被 async 函数
    直接调用 —— 除非它作为 `async_add_executor_job(...)` 的实参出现。
    这一条正是第 63 轮三处问题的共同形态（async → 同步助手 → 磁盘）。
"""

from __future__ import annotations

import ast
import builtins
from pathlib import Path

import pytest

_ROOT = Path(__file__).resolve().parent.parent
INTEG = _ROOT / "custom_components" / "lixiang_auto"
AUTH = INTEG / "auth_web.py"
CAR = INTEG / "car_image.py"
INIT = INTEG / "__init__.py"

# 事件循环里不该出现的同步文件操作（读/写/建目录/删除/改名）
_BLOCKING_ATTRS = frozenset({
    "write_text", "write_bytes", "read_text", "read_bytes",
    "mkdir", "touch", "unlink", "rename",
})
_BLOCKING_NAMES = frozenset({"open"})


def _top_nodes(func: ast.AST) -> list[ast.AST]:
    """`func` 自身节点的展平（不下钻嵌套函数/类的函数体）。"""
    out: list[ast.AST] = [func]

    def _walk(node: ast.AST) -> None:
        for child in ast.iter_child_nodes(node):
            if isinstance(child, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
                out.append(child)
                continue
            out.append(child)
            _walk(child)

    _walk(func)
    return out


def _blocking_io(func: ast.AST) -> list[str]:
    hits: list[str] = []
    for node in _top_nodes(func):
        if not isinstance(node, ast.Call):
            continue
        f = node.func
        if isinstance(f, ast.Attribute) and f.attr in _BLOCKING_ATTRS:
            hits.append(f"{f.attr}() 行 {getattr(node, 'lineno', '?')}")
        elif isinstance(f, ast.Name) and f.id in _BLOCKING_NAMES:
            hits.append(f"{f.id}() 行 {getattr(node, 'lineno', '?')}")
    return hits


def _called_names(func: ast.AST) -> set[str]:
    names: set[str] = set()
    for node in _top_nodes(func):
        if isinstance(node, ast.Call):
            f = node.func
            if isinstance(f, ast.Name):
                names.add(f.id)
            elif isinstance(f, ast.Attribute):
                names.add(f.attr)
    return names


def _executor_args(func: ast.AST) -> set[str]:
    """`async_add_executor_job(...)` 的实参名（`await` 与否都算）。"""
    out: set[str] = set()
    for node in _top_nodes(func):
        if not isinstance(node, ast.Call):
            continue
        f = node.func
        name = f.attr if isinstance(f, ast.Attribute) else getattr(f, "id", "")
        if name == "async_add_executor_job":
            out.update(a.id for a in node.args if isinstance(a, ast.Name))
    return out


def _modules() -> list[Path]:
    return sorted(INTEG.rglob("*.py"))


def test_no_direct_blocking_io_in_async_functions():
    """全库：任何 async 函数自身都不得直接做同步文件 IO。"""
    bad: list[str] = []
    for path in _modules():
        tree = ast.parse(path.read_text(encoding="utf-8"))
        for node in ast.walk(tree):
            if isinstance(node, ast.AsyncFunctionDef):
                hits = _blocking_io(node)
                if hits:
                    bad.append(f"{path.name}:{node.name} {hits}")
    assert bad == [], "async 函数里的同步文件 IO: " + "; ".join(bad)


def test_async_functions_offload_sync_io_helpers():
    """全库：async 不得直接调用「自己会读盘/写盘」的同步函数（须交给 executor）。"""
    bad: list[str] = []
    for path in _modules():
        tree = ast.parse(path.read_text(encoding="utf-8"))
        sync_io = {
            node.name
            for node in ast.walk(tree)
            if isinstance(node, ast.FunctionDef) and _blocking_io(node)
        }
        if not sync_io:
            continue
        for node in ast.walk(tree):
            if not isinstance(node, ast.AsyncFunctionDef):
                continue
            direct = (_called_names(node) & sync_io) - _executor_args(node)
            if direct:
                bad.append(f"{path.name}:{node.name} → {sorted(direct)}")
    assert bad == [], (
        "async 函数直接调用同步读盘/写盘助手（应包进 async_add_executor_job）: "
        + "; ".join(bad)
    )


# ───────────────────────────────────────────────────────────────────────────
# auth_web：模板只读一次 + 视图走 executor + 缺模板给 500
# ───────────────────────────────────────────────────────────────────────────
def _loader_ns() -> dict:
    """从 auth_web.py 切出 `_TEMPLATE` + `_load_login_html` 裸 exec（避开 aiohttp）。

    `_load_login_html` 里用到 `os` 与 `__file__` → 注入；`open` 留给测试可替换
    （exec 的 globals 优先于 builtins）。
    """
    import os

    src = AUTH.read_text(encoding="utf-8")
    chunk = src[src.index("_TEMPLATE: str | None = None"):
                src.index("class LiXiangLoginView")]
    ns: dict = {"os": os, "__file__": str(AUTH)}
    exec(chunk, ns)   # noqa: S102
    return ns


def _counter(real):
    class _C:
        def __init__(self):
            self.calls = 0

        def __call__(self, *a, **kw):
            self.calls += 1
            return real(*a, **kw)

    return _C()


def test_template_read_once_then_cached():
    ns = _loader_ns()
    counter = _counter(builtins.open)
    ns["open"] = counter
    ns["_TEMPLATE"] = None
    first = ns["_load_login_html"]()
    second = ns["_load_login_html"]()
    assert first == second and first
    assert counter.calls == 1, "模板必须只读一次（进程内不会变）"


def test_template_missing_raises_oserror():
    ns = _loader_ns()
    ns["_TEMPLATE"] = None

    def _boom(*a, **kw):
        raise FileNotFoundError("login_page.html")

    ns["open"] = _boom
    with pytest.raises(OSError):
        ns["_load_login_html"]()


def test_login_view_offloads_template_read():
    tree = ast.parse(AUTH.read_text(encoding="utf-8"))
    get = next(
        n for n in ast.walk(tree)
        if isinstance(n, ast.AsyncFunctionDef) and n.name == "get"
    )
    assert "async_add_executor_job" in _called_names(get), (
        "登录页视图必须把模板读取扔进 executor")
    assert "_load_login_html" in _executor_args(get), (
        "必须把 _load_login_html 本体交给 executor")
    assert "500" in ast.unparse(get), "模板缺失应换成 500 页面而不是 traceback"


# ───────────────────────────────────────────────────────────────────────────
# car_image：建目录与清理都在 executor 里
# ───────────────────────────────────────────────────────────────────────────
def _car_download() -> ast.AsyncFunctionDef:
    tree = ast.parse(CAR.read_text(encoding="utf-8"))
    return next(
        n for n in ast.walk(tree)
        if isinstance(n, ast.AsyncFunctionDef) and n.name == "_async_download"
    )


def test_download_has_no_top_level_dir_io():
    assert _blocking_io(_car_download()) == [], (
        "下载协程顶层不得 mkdir/unlink/exists —— 这些要进 executor")


def test_download_write_helper_creates_dir():
    fn = _car_download()
    nested = {
        n.name: n for n in _top_nodes(fn)
        if isinstance(n, ast.FunctionDef) and n is not fn
    }
    assert "_write" in nested and "mkdir" in ast.unparse(nested["_write"]), (
        "建目录必须并进 executor 里的 _write")
    assert "_remove_tmp" in nested, "失败清理要单独包成 _remove_tmp 走 executor"
    assert "_remove_tmp" in _executor_args(fn), "清理函数必须交给 executor"


# ───────────────────────────────────────────────────────────────────────────
# __init__：asset-version 视图与 setup 的 mkdir
# ─────────────────────────────────────────────────────────────────________
def test_asset_version_view_offloads_manifest_read():
    tree = ast.parse(INIT.read_text(encoding="utf-8"))
    view = next(
        n for n in ast.walk(tree)
        if isinstance(n, ast.ClassDef) and n.name == "LiXiangAssetVersionView"
    )
    get = next(
        n for n in ast.walk(view)
        if isinstance(n, ast.AsyncFunctionDef) and n.name == "get"
    )
    assert "_integration_version" in _executor_args(get), (
        "manifest 读盘必须交给 executor（首次请求也会 open 一次）")


def test_frontend_setup_mkdir_offloaded():
    tree = ast.parse(INIT.read_text(encoding="utf-8"))
    setup = next(
        n for n in ast.walk(tree)
        if isinstance(n, ast.AsyncFunctionDef) and n.name == "_async_register_frontend"
    )
    assert _blocking_io(setup) == [], "setup 里不得直接 mkdir"
    assert "_mk_car_dir" in _executor_args(setup), "建缓存目录要交给 executor"
