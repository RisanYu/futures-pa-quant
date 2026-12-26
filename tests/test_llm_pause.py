"""LLM 暂停开关回归(人工决定2026-12-23)：state/llm_paused.json 存在=暂停。

全部指向临时路径，不碰真实状态。
"""
from __future__ import annotations

import sys
import tempfile
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from workflow import llm_pause

FAILS = []


def check(name, cond):
    print(f"[{'OK' if cond else 'FAIL'}] {name}")
    if not cond:
        FAILS.append(name)


def main():
    tmp = Path(tempfile.mkdtemp()) / "llm_paused.json"
    with patch.object(llm_pause, "PATH", tmp):
        check("无文件=未暂停", not llm_pause.paused())
        llm_pause.pause("测试暂停")
        check("写文件=暂停", llm_pause.paused())
        check("reason可读", "测试暂停" in llm_pause.reason())
        llm_pause.resume()
        check("删文件=恢复", not llm_pause.paused())
        check("重复恢复不报错", llm_pause.resume() is False)
    print(f"=== llm_pause {len(FAILS)} 失败 ===")
    sys.exit(1 if FAILS else 0)


if __name__ == "__main__":
    main()
