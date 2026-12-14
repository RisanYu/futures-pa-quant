"""夜间因子挖掘：收盘总结后自动运行，把各品种模型续训到目标步数。

特点：
  - 断点续训：从检查点继续，步数跨夜累加，没训完的明晚接着训。
  - 到点必停：默认次日 08:30 截止，不占用盘中算力。
  - 互斥锁：与 train_all_factors.py 共用一把锁，不会同时训练。

用法：
    python nightly_mine.py                  目标 1000 步，忙则退出
    python nightly_mine.py --wait           忙则等待（手动启动今晚任务时用）
    python nightly_mine.py --steps 300      自定义目标步数
"""
from __future__ import annotations

import argparse
import json
import subprocess
import time
from datetime import datetime, timedelta
from pathlib import Path

from filelock import FileLock, Timeout

from workflow.calendar import is_trading_day
from workflow.settings import ALPHA_BATCH_SIZE, ALPHA_REPO, ALPHA_WORK_DIR, DATA_DIR, PYTHON, ROOT, STATE_DIR, UNIVERSE

WORKER = ROOT / "workflow" / "alpha_worker.py"
MINING_LOCK = STATE_DIR / "mining.lock"


def prune_checkpoints(code: str) -> int:
    """每个品种只保留最新检查点，续训只需要它；返回删除个数。"""
    files = sorted(ALPHA_WORK_DIR.glob(f"checkpoints/ckpt_{code}_step_*.pt"))
    removed = 0
    for old in files[:-1]:
        old.unlink(missing_ok=True)
        removed += 1
    return removed


def next_busy_start() -> datetime:
    """下一个“需要让出 CPU”的时刻：最近一个交易日的 08:00（开盘前留缓冲）。"""
    candidate = datetime.now().replace(hour=8, minute=0, second=0, microsecond=0)
    while candidate <= datetime.now() or not is_trading_day(candidate.date()):
        candidate += timedelta(days=1)
    return candidate


def next_deadline(hour: int = 8, minute: int = 30) -> datetime:
    now = datetime.now()
    deadline = now.replace(hour=hour, minute=minute, second=0, microsecond=0)
    if deadline <= now:
        deadline += timedelta(days=1)
    return deadline


def current_steps(code: str) -> int:
    """检查点里已完成的步数。"""
    checkpoints = sorted(ALPHA_WORK_DIR.glob(f"checkpoints/ckpt_{code}_step_*.pt"))
    if not checkpoints:
        return 0
    try:
        return int(checkpoints[-1].stem.rsplit("_", 1)[-1])
    except ValueError:
        return 0


def main() -> None:
    parser = argparse.ArgumentParser(description="夜间因子挖掘")
    parser.add_argument("--steps", type=int, default=1000, help="每个品种的目标累计步数")
    parser.add_argument("--step-increment", type=int, default=500, help="全部达标后目标自动提升的步数")
    parser.add_argument("--batch", type=int, default=ALPHA_BATCH_SIZE)
    parser.add_argument("--wait", action="store_true", help="已有训练在跑时等待而不是退出")
    args = parser.parse_args()

    STATE_DIR.mkdir(parents=True, exist_ok=True)
    lock = FileLock(str(MINING_LOCK), timeout=None if args.wait else 0)
    try:
        lock.acquire()
    except Timeout:
        print("已有训练任务在运行，本次退出", flush=True)
        return

    deadline = next_busy_start()
    target = args.steps
    print(f"夜间挖掘开始，目标 {target} 步/品种，截止 {deadline:%m-%d %H:%M}（CPU 闲置时持续挖掘）", flush=True)

    while datetime.now() < deadline:
        now = datetime.now()
        from workflow import contracts

        if contracts.in_night(now):
            wake = now.replace(hour=23, minute=0, second=0, microsecond=0)
            print("[夜盘让路] 暂停训练至 23:00，实时交易经验优先", flush=True)
            time.sleep(max(1, (wake - now).total_seconds()))
            continue
        progressed = False
        for variety in UNIVERSE:
            if datetime.now() >= deadline:
                break
            remaining = (deadline - datetime.now()).total_seconds()
            if remaining < 120:
                print("接近截止时间，停止启动新训练", flush=True)
                break
            removed = prune_checkpoints(variety.code)
            if removed:
                print(f"[清理] {variety.name} 删除旧检查点 {removed} 个", flush=True)
            done = current_steps(variety.code)
            if done >= target:
                continue
            data_file = DATA_DIR / f"{variety.code}_D1.parquet"
            if not data_file.exists():
                print(f"[跳过] {variety.name} 缺少日线数据", flush=True)
                continue
            progressed = True
            print(f"[续训] {variety.name} {done} -> {target} 步，剩余窗口 {remaining/60:.0f} 分钟", flush=True)
            log_path = ALPHA_WORK_DIR / f"night_{variety.code}.log"
            started = time.time()
            with open(log_path, "w", encoding="utf-8") as log:
                process = subprocess.Popen(
                    [PYTHON, "-X", "utf8", str(WORKER), "--repo", str(ALPHA_REPO),
                     "train", "--data-file", str(data_file), "--steps", str(target),
                     "--batch", str(args.batch)],
                    cwd=ALPHA_WORK_DIR, stdout=log, stderr=subprocess.STDOUT,
                    creationflags=subprocess.CREATE_NO_WINDOW,
                )
                while process.poll() is None:
                    if datetime.now() >= deadline:
                        process.terminate()
                        try:
                            process.wait(timeout=30)
                        except subprocess.TimeoutExpired:
                            process.kill()
                        print(f"[到点停止] {variety.name}，进度已存检查点，下次续训", flush=True)
                        break
                    time.sleep(10)
            score = None
            try:
                score = json.loads((ALPHA_WORK_DIR / "strategies" / f"best_{variety.code}.json").read_text(encoding="utf-8")).get("best_score")
            except (OSError, json.JSONDecodeError):
                pass
            print(f"[结束] {variety.name} 现在 {current_steps(variety.code)} 步 得分 {score} 用时 {(time.time()-started)/60:.1f} 分钟", flush=True)
            prune_checkpoints(variety.code)
            subprocess.run(
                [PYTHON, "-X", "utf8", str(ROOT / "validate_factors.py"), "--symbols", variety.code],
                cwd=ROOT, capture_output=True,
            )
            print(f"[回测] {variety.name} 检验完成", flush=True)

        if not progressed and datetime.now() < deadline:
            print(f"[升级] 全部品种已到 {target} 步，目标提升到 {target + args.step_increment}", flush=True)
            target += args.step_increment

    print("夜间挖掘本轮结束（到达截止时间）", flush=True)


if __name__ == "__main__":
    main()
