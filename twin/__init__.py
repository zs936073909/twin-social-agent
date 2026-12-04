"""微信 AI 分身。"""
import sys
from pathlib import Path

__version__ = "0.1.0"

_FORK = Path(__file__).resolve().parent.parent / "vendor" / "wechatauto_fork"
if _FORK.exists() and str(_FORK) not in sys.path:
    sys.path.insert(0, str(_FORK))

