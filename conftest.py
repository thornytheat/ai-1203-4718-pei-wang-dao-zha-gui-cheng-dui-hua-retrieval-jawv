"""让 pytest 在仓库根目录直接运行时也能导入 ``src/`` 布局的包。

README 推荐使用 ``PYTHONPATH=src python3 -m unittest discover``；
本文件仅为 pytest 收集提供等价的路径引导，不影响标准库 unittest 流程。
"""

from __future__ import annotations

import sys
from pathlib import Path

_SRC = Path(__file__).resolve().parent / "src"
if _SRC.is_dir() and str(_SRC) not in sys.path:
    sys.path.insert(0, str(_SRC))
