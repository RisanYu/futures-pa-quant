"""每天收盘后运行一次完整工作流，输出写入按日期命名的日志。供计划任务调用。

收盘总结完成后自动接续夜间因子挖掘（nightly_mine.py）。
"""
from __future__ import annotations

import subprocess
import sys
from datetime import datetime

from workflow import llm_pause
from workflow.calendar import is_trading_day
from workflow.settings import PYTHON, ROOT, STATE_DIR

import run_workflow

STATE_DIR.mkdir(parents=True, exist_ok=True)
log_path = STATE_DIR / f"daily_close_{datetime.now():%Y%m%d}.log"
with open(log_path, "w", encoding="utf-8") as output:
    sys.stdout = output
    sys.stderr = output
    if llm_pause.paused():
        print("LLM 轮询已暂停（state/llm_paused.json）：跳过收盘 LLM 分析、夜间练习")
    elif is_trading_day():
        run_workflow.main()
        import loss_review

        loss_review.main()
    else:
        print("今天不是交易日，跳过收盘分析")

# 收盘总结完毕：交易日先接续夜间 AI 练习（练习结束后自动接续因子挖掘）；非交易日直接挖掘
if llm_pause.paused():
    pass
elif is_trading_day():
    with open(STATE_DIR / "nightly_practice.log", "a", encoding="utf-8") as practice_log:
        subprocess.Popen(
            [PYTHON, "-X", "utf8", str(ROOT / "nightly_practice.py")],
            cwd=ROOT,
            stdout=practice_log,
            stderr=subprocess.STDOUT,
            creationflags=subprocess.DETACHED_PROCESS | subprocess.CREATE_NEW_PROCESS_GROUP | subprocess.CREATE_NO_WINDOW,
        )
else:
    with open(STATE_DIR / "nightly_mine.log", "a", encoding="utf-8") as mine_log:
        subprocess.Popen(
            [PYTHON, "-X", "utf8", str(ROOT / "nightly_mine.py")],
            cwd=ROOT,
            stdout=mine_log,
            stderr=subprocess.STDOUT,
            creationflags=subprocess.DETACHED_PROCESS | subprocess.CREATE_NEW_PROCESS_GROUP | subprocess.CREATE_NO_WINDOW,
        )
