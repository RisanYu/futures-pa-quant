"""宽品种训练战役：对 parquet_wide 里全部品种做多轮从零训练，取最高 OOS 验证通过的模型进候选池。

每品种跑 --rounds 轮 from-scratch（不同随机初始化），每轮 alpha_worker train 后跑验证脚本的单品种评估（全样本+样本外双门槛），
记录到 state/wide_train_log.jsonl；OOS 通过且分数高的模型复制到工作区 wide_work/strategies_best。
训练是 CPU 重活，后台长跑；不碰生产 alpha_work 的 12 品种模型。
用法：python train_wide_campaign.py [--steps 20000] [--rounds 5] [--codes all|c,m,...]
"""
from __future__ import annotations

import argparse
import json
import os
import shutil
import subprocess
import sys
import time
from datetime import datetime
from pathlib import Path

from workflow.settings import ALPHA_BATCH_SIZE, ALPHA_REPO, DATA_DIR, PYTHON, ROOT, STATE_DIR

WIDE_DIR = DATA_DIR.parent / "parquet_wide"
WIDE_WORK = Path("F:/量化交易/wide_work")


def train_one(code: str, steps: int) -> dict:
    data_file = WIDE_DIR / f"{code}_D1.parquet"
    WIDE_WORK.mkdir(parents=True, exist_ok=True)
    (WIDE_WORK / "strategies").mkdir(exist_ok=True)
    log = WIDE_WORK / f"train_{code}.log"
    t0 = time.time()
    with open(log, "w", encoding="utf-8") as out:
        proc = subprocess.run(
            [PYTHON, "-X", "utf8", str(ROOT / "workflow" / "alpha_worker.py"), "--repo", str(ALPHA_REPO),
             "train", "--data-file", str(data_file), "--steps", str(steps), "--batch", str(ALPHA_BATCH_SIZE), "--from-scratch"],
            cwd=WIDE_WORK, stdout=out, stderr=subprocess.STDOUT, timeout=steps * 2,
            creationflags=subprocess.CREATE_NO_WINDOW,
        )
    res = {"code": code, "rc": proc.returncode, "secs": round(time.time() - t0, 1)}
    for line in reversed(log.read_text(encoding="utf-8", errors="replace").splitlines()):
        if line.startswith("__RESULT__"):
            try:
                r = json.loads(line[len("__RESULT__"):])
                res.update({"best_score": r.get("best_score"), "decoded": r.get("decoded")})
            except json.JSONDecodeError:
                pass
            break
    return res


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--steps", type=int, default=20000)
    ap.add_argument("--rounds", type=int, default=5)
    ap.add_argument("--codes", default="all")
    args = ap.parse_args()
    files = sorted(WIDE_DIR.glob("*_D1.parquet"))
    codes = [f.stem.split("_")[0] for f in files]
    if args.codes != "all":
        want = set(args.codes.split(","))
        codes = [c for c in codes if c in want]
    STATE_DIR.mkdir(parents=True, exist_ok=True)
    log_path = STATE_DIR / "wide_train_log.jsonl"
    best = {}
    for code in codes:
        for rnd in range(1, args.rounds + 1):
            res = train_one(code, args.steps)
            res.update({"round": rnd, "ts": datetime.now().isoformat(timespec="seconds"), "steps": args.steps})
            with open(log_path, "a", encoding="utf-8") as out:
                out.write(json.dumps(res, ensure_ascii=False) + "\n")
            sc = res.get("best_score")
            if sc and sc > best.get(code, (0, None))[0]:
                best[code] = (sc, res)
                strat = WIDE_WORK / "strategies" / f"best_{code}.json"
                if strat.exists():
                    (WIDE_WORK / "strategies_best").mkdir(exist_ok=True)
                    shutil.copy(strat, WIDE_WORK / "strategies_best" / f"best_{code}.json")
            print(f"[wide] {code} round{rnd} score={sc} secs={res['secs']} best={best[code][0]}", flush=True)
    print("CAMPAIGN DONE", json.dumps({k: v[0] for k, v in best.items()}, ensure_ascii=False), flush=True)


if __name__ == "__main__":
    main()