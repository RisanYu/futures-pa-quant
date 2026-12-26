"""看门狗：每隔几分钟自检，缺什么起什么。由计划任务 QuantTradingWatchdog 每 10 分钟调用。

职责：
  - 监控网页（公网 8443 HTTPS、本地 3000）没在跑就拉起
  - QQ 推送循环没在跑就拉起
  - 交易日 08:45-15:05 之间，交易时段守护没在跑就拉起
"""
from __future__ import annotations

import subprocess
import sys
from datetime import datetime, time as clock
from pathlib import Path

ROOT = Path(__file__).resolve().parent
sys.path.insert(0, str(ROOT))

from workflow import llm_pause
from workflow.calendar import is_trading_day

PYTHON = r"E:\quant\.venv\Scripts\python.exe"
PYTHONW = r"E:\quant\.venv\Scripts\pythonw.exe"
STATE = ROOT / "state"
LOG = STATE / "watchdog.log"


def log(message: str) -> None:
    STATE.mkdir(parents=True, exist_ok=True)
    with open(LOG, "a", encoding="utf-8") as out:
        out.write(f"{datetime.now():%Y-%m-%d %H:%M:%S} {message}\n")


def running(keyword: str, exclude: str | None = None) -> bool:
    condition = f"$_.CommandLine -like '*{keyword}*'"
    if exclude:
        condition += f" -and $_.CommandLine -notlike '*{exclude}*'"
    query = (
        "Get-CimInstance Win32_Process -Filter \"Name like 'python%' or Name='llama-server.exe'\" | "
        f"Where-Object {{ {condition} }} | Measure-Object | "
        "Select-Object -ExpandProperty Count"
    )
    result = subprocess.run(["powershell", "-NoProfile", "-Command", query], capture_output=True, text=True, timeout=60,
                            creationflags=subprocess.CREATE_NO_WINDOW)
    try:
        return int((result.stdout or "0").strip()) > 0
    except ValueError:
        return False


def start(args: list[str], windowless: bool = True) -> None:
    exe = PYTHONW if windowless else PYTHON
    subprocess.Popen(
        [exe, *args],
        cwd=str(ROOT),
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        creationflags=subprocess.DETACHED_PROCESS | subprocess.CREATE_NEW_PROCESS_GROUP,
    )


def start_logged(args: list[str], log_path: Path) -> None:
    """启动并让输出写入日志文件，便于追踪。"""
    STATE.mkdir(parents=True, exist_ok=True)
    with open(log_path, "a", encoding="utf-8") as out:
        subprocess.Popen(
            [PYTHONW, *args],
            cwd=str(ROOT),
            stdout=out,
            stderr=subprocess.STDOUT,
            creationflags=subprocess.DETACHED_PROCESS | subprocess.CREATE_NEW_PROCESS_GROUP,
        )


def start_bat(bat_path: Path) -> None:
    # 经隐藏 vbs 启动，避免可见控制台窗口反复弹出
    subprocess.Popen(
        ["wscript.exe", str(ROOT / "QQ隐藏启动.vbs")],
        cwd=str(ROOT),
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        creationflags=subprocess.DETACHED_PROCESS | subprocess.CREATE_NEW_PROCESS_GROUP,
    )


def in_trading_hours(now: datetime) -> bool:
    if not is_trading_day(now.date()):
        return False
    t = now.time()
    return (clock(8, 45) <= t <= clock(15, 5)) or (clock(20, 45) <= t <= clock(23, 5))


def main() -> None:
    now = datetime.now()
    started = []

    if not running("dashboard\\server.py --public"):
        start(["-X", "utf8", "dashboard\\server.py", "--public", "--tls"])
        started.append("公网监控8443")
    if not running("dashboard\\server.py", exclude="--public"):
        start(["-X", "utf8", "dashboard\\server.py"])
        started.append("本地监控3000")
    if not running("qq_bot_adapter.py"):
        start_bat(ROOT / "QQ推送.bat")
        started.append("QQ推送")
    if not running("run_data_sync.py"):
        start_logged(["-u", "-X", "utf8", "run_data_sync.py"], STATE / "data_sync.log")
        started.append("数据同步")
    if in_trading_hours(now):
        if not running("run_session.py") and not llm_pause.paused():
            start(["-X", "utf8", "run_session.py", "--night"])
            started.append("交易时段守护")
        if not running("run_guardian.py"):
            start(["-X", "utf8", "run_guardian.py"])
            started.append("风控守护")
    if not running("run_health_monitor.py"):
        start_logged(["-u", "-X", "utf8", "run_health_monitor.py"], STATE / "health.log")
        started.append("健康监控")
    from workflow.settings import LOCAL_LLM_ENABLED, LOCAL_MODEL_PATH
    from pathlib import Path as _P

    if LOCAL_LLM_ENABLED and _P(LOCAL_MODEL_PATH).exists() and not running("llama-server.exe"):
        start_logged(["-u", "-X", "utf8", "run_local_llm.py"], STATE / "local_llm_launch.log")
        started.append("本地推理")
    # 周五收盘后出周度资金曲线报告（检验模拟盘一周经不经得起震荡）
    if now.weekday() == 4 and now.time() >= clock(15, 40):
        marker = STATE / f"weekly_{now:%G%V}.done"
        if not marker.exists() and not running("weekly_report.py"):
            start_logged(["-u", "-X", "utf8", "weekly_report.py"], STATE / "weekly_report.log")
            started.append("周度资金曲线报告")

    # 收盘后先做夜间 AI 练习（限量场景），练习结束会自动接续挖掘；周末也练（离线场景不依赖行情）
    if ((is_trading_day(now.date()) and now.time() >= clock(15, 35)) or not is_trading_day(now.date())) and not llm_pause.paused():
        marker = STATE / f"practice_{now:%Y%m%d}.done"
        if not marker.exists() and not running("nightly_practice.py"):
            start_logged(["-u", "-X", "utf8", "nightly_practice.py"], STATE / "nightly_practice.log")
            started.append("夜间AI练习")

    # 周末模拟盘：休市无新行情，用同一引擎回放历史窗口攒离线证据（人工批准2026-12-19）
    if not is_trading_day(now.date()) and not running("run_weekend_sim.py"):
        start_logged(["-u", "-X", "utf8", "run_weekend_sim.py"], STATE / "weekend_sim.log")
        started.append("周末回放模拟")

    # CPU 闲置就挖因子：交易日 8:00-15:30 之外、非交易日全天；练习在跑时让路
    busy = is_trading_day(now.date()) and (clock(8, 0) <= now.time() <= clock(15, 30) or clock(21, 0) <= now.time() <= clock(23, 0))
    # 自改进循环：每日空闲时跑一轮 测试→记录→回归告警
    si_marker = STATE / f"self_improve_{now:%Y%m%d}.done"
    if not busy and not si_marker.exists() and not running("self_improve.py"):
        start_logged(["-u", "-X", "utf8", "self_improve.py"], STATE / "self_improve.log")
        started.append("自改进循环")
    if not busy and not running("nightly_mine.py") and not running("alpha_worker.py") and not running("nightly_practice.py"):
        start_logged(["-u", "-X", "utf8", "nightly_mine.py", "--steps", "1000"], STATE / "nightly_mine.log")
        started.append("夜间挖掘")

    if started:
        log("已拉起：" + "、".join(started))


if __name__ == "__main__":
    main()
