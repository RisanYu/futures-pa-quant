"""LLM 轮询暂停开关（人工决定 2026-12-23：无实盘收益前 0 元/天，只留规则守护）。

state/llm_paused.json 存在即暂停：
  - run_session.py 启动即退出、循环中途检测到也退出（不再每 5 分钟调 PA/经理 LLM）
  - watchdog.py / run_health_monitor.py 不再拉起交易时段守护与夜间 AI 练习
  - run_daily_close.py 跳过收盘 LLM 分析与夜间练习
规则守护 run_guardian.py（3 秒止损止盈/条件单，不调用大模型）照常运行。
删除该文件即恢复。
"""
from __future__ import annotations

import json
from datetime import datetime

from .settings import STATE_DIR

PATH = STATE_DIR / "llm_paused.json"


def paused() -> bool:
    return PATH.exists()


def reason() -> str:
    try:
        return str(json.loads(PATH.read_text(encoding="utf-8")).get("reason") or "LLM轮询已暂停")
    except (OSError, json.JSONDecodeError):
        return "LLM轮询已暂停"


def pause(reason_text: str) -> dict:
    STATE_DIR.mkdir(parents=True, exist_ok=True)
    data = {"since": datetime.now().isoformat(timespec="seconds"), "reason": reason_text}
    PATH.write_text(json.dumps(data, ensure_ascii=False, indent=1), encoding="utf-8")
    return data


def resume() -> bool:
    try:
        PATH.unlink()
        return True
    except OSError:
        return False
