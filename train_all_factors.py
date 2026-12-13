"""为缺少因子模型的品种补训 AlphaMaster 模型。

用法：
    python train_all_factors.py                 补训所有缺失品种，默认 40 步
    python train_all_factors.py --steps 100     更多步数，质量更好但更慢
    python train_all_factors.py --symbols c,fg  只训指定品种
    python train_all_factors.py --force         已有模型也重训
"""
from __future__ import annotations

import argparse
import json
import subprocess
import time
from pathlib import Path

from filelock import FileLock, Timeout

from workflow.settings import ALPHA_BATCH_SIZE, ALPHA_REPO, ALPHA_WORK_DIR, DATA_DIR, PYTHON, ROOT, STATE_DIR, UNIVERSE

WORKER = ROOT / "workflow" / "alpha_worker.py"
MINING_LOCK = STATE_DIR / "mining.lock"


def valid_strategy(path: Path) -> bool:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return False
    return bool(data.get("formula")) and float(data.get("best_score") or 0) > 0


def main() -> None:
    parser = argparse.ArgumentParser(description="批量补训因子模型")
    parser.add_argument("--steps", type=int, default=40)
    parser.add_argument("--batch", type=int, default=ALPHA_BATCH_SIZE)
    parser.add_argument("--symbols", help="逗号分隔的品种代码，默认全部缺失品种")
    parser.add_argument("--force", action="store_true")
    args = parser.parse_args()

    wanted = set(args.symbols.split(",")) if args.symbols else None
    ALPHA_WORK_DIR.mkdir(parents=True, exist_ok=True)
    try:
        lock = FileLock(str(MINING_LOCK), timeout=0)
        lock.acquire()
    except Timeout:
        print("已有训练任务在运行，本次退出", flush=True)
        return
    results = []
    for variety in UNIVERSE:
        if wanted and variety.code not in wanted:
            continue
        strategy = ALPHA_WORK_DIR / "strategies" / f"best_{variety.code}.json"
        if valid_strategy(strategy) and not args.force:
            print(f"[跳过] {variety.name} 已有模型", flush=True)
            continue
        data_file = DATA_DIR / f"{variety.code}_D1.parquet"
        if not data_file.exists():
            print(f"[跳过] {variety.name} 缺少日线数据", flush=True)
            continue
        print(f"[训练] {variety.name} {args.steps} 步 ...", flush=True)
        started = time.time()
        log_path = ALPHA_WORK_DIR / f"train_{variety.code}.log"
        with open(log_path, "w", encoding="utf-8") as log:
            process = subprocess.run(
                [PYTHON, "-X", "utf8", str(WORKER), "--repo", str(ALPHA_REPO),
                 "train", "--data-file", str(data_file), "--steps", str(args.steps),
                 "--batch", str(args.batch), "--from-scratch"],
                cwd=ALPHA_WORK_DIR, stdout=log, stderr=subprocess.STDOUT,
            )
        elapsed = time.time() - started
        score = None
        try:
            score = json.loads(strategy.read_text(encoding="utf-8")).get("best_score")
        except (OSError, json.JSONDecodeError):
            pass
        ok = process.returncode == 0 and valid_strategy(strategy)
        results.append((variety.name, ok, score, elapsed))
        print(f"[{'完成' if ok else '失败'}] {variety.name} 得分 {score} 用时 {elapsed:.0f}s", flush=True)
        if ok:
            subprocess.run([PYTHON, "-X", "utf8", str(ROOT / "validate_factors.py"), "--symbols", variety.code], cwd=ROOT, capture_output=True)

    print("\n=== 汇总 ===", flush=True)
    for name, ok, score, elapsed in results:
        print(f"{name}: {'成功' if ok else '失败'} 得分 {score} {elapsed:.0f}s", flush=True)
    missing = [v.name for v in UNIVERSE if not valid_strategy(ALPHA_WORK_DIR / "strategies" / f"best_{v.code}.json")]
    print("仍缺模型:", "、".join(missing) if missing else "无", flush=True)


if __name__ == "__main__":
    main()
