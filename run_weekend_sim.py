"""周末模拟盘：休市无新行情，用同一执行引擎回放历史窗口攒离线证据（与真实模拟盘证据分开记）。

每批随机抽 N 个 60 日窗口穿过 drawdown_replay.replay（含1m同根解析/40天时间止损/保本线棘轮），
追加 state/weekend_sim.jsonl 并写汇总；不计入证明门槛的"模拟平仓"，只作离线证据与压测。
用法：python run_weekend_sim.py [--batch 12] [--interval-min 30]
"""
from __future__ import annotations

import argparse
import json
import time
from datetime import datetime

import numpy as np

from workflow.calendar import is_trading_day
from workflow.risk import BY_CODE
from workflow.settings import STATE_DIR
from workflow import store

import drawdown_replay


def run_batch(batch: int, seed: int) -> dict:
    rng = np.random.default_rng(seed)
    codes = [c for c in BY_CODE if (store.load_candles(c, "D1") is not None and len(store.load_candles(c, "D1")) >= 120)]
    pnls: list[float] = []
    segs = 0
    breaches = 0
    max_dd = 0.0
    for _ in range(batch):
        if not codes:
            break
        code = codes[int(rng.integers(0, len(codes)))]
        df = store.load_candles(code, "D1")
        start = int(rng.integers(80, len(df) - 61))
        r = drawdown_replay.replay(code, "auto", start, start + 60)
        segs += 1
        breaches += bool(r["floor_breached"])
        max_dd = max(max_dd, r["max_dd_pct"])
        pnls += r.get("trade_pnls") or []
    arr = np.array(pnls) if pnls else np.array([0.0])
    return {
        "ts": datetime.now().isoformat(timespec="seconds"),
        "segments": segs,
        "closes": len(pnls),
        "mean": round(float(arr.mean()), 1),
        "win": round(float((arr > 0).mean() * 100), 1),
        "net": round(float(arr.sum()), 1),
        "max_dd_pct": round(max_dd, 2),
        "floor_breaches": breaches,
    }


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--batch", type=int, default=12)
    ap.add_argument("--interval-min", type=float, default=30)
    ap.add_argument("--once", action="store_true")
    args = ap.parse_args()
    STATE_DIR.mkdir(parents=True, exist_ok=True)
    journal = STATE_DIR / "weekend_sim.jsonl"
    while True:
        if is_trading_day(datetime.now().date()):
            print("交易日：周末回放退出，真实模拟盘接管", flush=True)
            return
        seed = int(datetime.now().strftime("%Y%m%d%H")) // 1
        rec = run_batch(args.batch, seed)
        with open(journal, "a", encoding="utf-8") as out:
            out.write(json.dumps(rec, ensure_ascii=False) + "\n")
        (STATE_DIR / "weekend_sim_summary.json").write_text(json.dumps(rec, ensure_ascii=False, indent=1), encoding="utf-8")
        print(f"[周末回放] {rec['segments']}段 {rec['closes']}笔 均{rec['mean']}元 胜率{rec['win']}% "
              f"净{rec['net']}元 最大回撤{rec['max_dd_pct']}% 触线{rec['floor_breaches']}", flush=True)
        if args.once:
            return
        time.sleep(args.interval_min * 60)


if __name__ == "__main__":
    main()