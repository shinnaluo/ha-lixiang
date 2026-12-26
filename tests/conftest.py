"""pytest 配置

★ 架构方案 T0：先测 render() 纯函数，不碰 HA 运行时。
  rendering.py 刻意不依赖 homeassistant 包，所以测试无需 HA 环境。
"""

# ★ 2026-12-26（本 fork 修复）：先把会被遮蔽的 stdlib 模块固化进 sys.modules。
#
#   集成目录里有 select.py / secrets.py / time.py 三个与 stdlib 同名的模块
#   （HA 平台文件名必须是平台名，不能重命名）。只要有任何一个文件把集成目录
#   插到 sys.path 前面（老 conftest、以及 test_command_table_consistency /
#   test_m01_state_mapping / test_bugfixes_* / test_optimistic 等多处都这么干过），
#   后续第一次 `import secrets` / `import select` 就会拿到集成里的同名模块：
#     · numpy.random 的 bit_generator 会 `from secrets import randbits`
#       → ImportError: cannot import name randbits（像素/图片测试连带失败）；
#     · `import select` 拿到 HA 的 SelectEntity 模块 → 依赖 select 的库行为异常。
#   这些模块一旦进 sys.modules 就不会被 sys.path 顺序影响，因此在导入任何被测
#   模块之前先绑定 stdlib 版本，是最省事、覆盖最广的修法（不必逐个改各测试文件
#   里的 sys.path.insert(0, ...)）。
import secrets  # noqa: F401  —— 必须最先固化（numpy.random 依赖它）
import select  # noqa: F401
import selectors  # noqa: F401
import time  # noqa: F401

import sys
from pathlib import Path

# 把集成目录加入 sys.path，使 `import rendering` 可用。
# 同理用 append：放到末尾不遮蔽 stdlib（上面已固化，这里是双保险），
# 而 `import rendering` / `signals` / `iot2_settings` 这些独有名字仍能解析。
INTEGRATION_DIR = Path(__file__).resolve().parent.parent / "custom_components" / "lixiang_auto"
if str(INTEGRATION_DIR) not in sys.path:
    sys.path.append(str(INTEGRATION_DIR))
