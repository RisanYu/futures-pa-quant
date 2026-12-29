"""克隆后首次运行回归：空库能建表；WorkflowState 声明 open_fast（否则 --open-fast 被 LangGraph 丢弃）。"""
from __future__ import annotations

import sys
import tempfile
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from workflow import store
from workflow.nodes import WorkflowState

FAILS = []


def check(name, cond):
    print(f"[{'OK' if cond else 'FAIL'}] {name}")
    if not cond:
        FAILS.append(name)


def main():
    tmp = Path(tempfile.mkdtemp())
    with patch.object(store, "DB_PATH", tmp / "quant.db"), patch.object(store, "STATE_DIR", tmp):
        store.init_db()
        tabs = {r["name"] for r in store.query("SELECT name FROM sqlite_master WHERE type='table'")}
        check("空库 init_db 建出 candles/decisions/fills/practice", {"candles", "decisions", "fills", "practice"} <= tabs)
        cols = [r["name"] for r in store.query("PRAGMA table_info(candles)")]
        check("candles 含迁移列 src", "src" in cols)
        # 二次 init 幂等
        store.init_db()
        check("重复 init_db 不报错", True)
    check("WorkflowState 含 open_fast 字段", "open_fast" in getattr(WorkflowState, "__annotations__", {}))
    print(f"=== clone_bootstrap {len(FAILS)} 失败 ===")
    sys.exit(1 if FAILS else 0)


if __name__ == "__main__":
    main()
