"""周末回放模拟：replay 返回逐笔盈亏且与平仓数一致；run_batch 汇总口径正确、不写真实状态。"""
from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import drawdown_replay
import run_weekend_sim as ws
from workflow import store

FAILS = []


def check(name, cond, detail=""):
    print(f"[{'OK' if cond else 'FAIL'}] {name} {detail}")
    if not cond:
        FAILS.append(name)


def main():
    df = store.load_candles("cs", "D1")
    r = drawdown_replay.replay("cs", "auto", len(df) - 200, len(df) - 140)
    check("replay含逐笔盈亏", isinstance(r.get("trade_pnls"), list))
    check("逐笔数=平仓数", len(r["trade_pnls"]) == r["closes"], f"{len(r['trade_pnls'])}/{r['closes']}")
    rec = ws.run_batch(4, 20261219)
    check("批次含段数/笔数/均值/胜率/触线", all(k in rec for k in ("segments", "closes", "mean", "win", "net", "max_dd_pct", "floor_breaches")))
    check("批次段数=4", rec["segments"] == 4, rec["segments"])
    rec2 = ws.run_batch(4, 202612191030)
    check("分钟级种子不再产生重复批次", (rec2["closes"], rec2["net"]) != (rec["closes"], rec["net"]), f"{rec['net']} vs {rec2['net']}")
    from dashboard import server

    w = server._weekend()
    check("周末状态接口字段齐", all(k in w for k in ("trading_day", "last_fill", "weekend_batches", "weekend_closes", "weekend_mean", "heartbeat")))
    check("心跳含session/weekend", "session" in w["heartbeat"] and "weekend" in w["heartbeat"])
    import inspect
    import run_data_sync
    import run_health_monitor

    src = inspect.getsource(run_data_sync.main)
    hb_sec = 600 if "last_hb >= 600" in src else (1800 if "last_hb >= 1800" in src else 0)
    mon_src = inspect.getsource(run_health_monitor)
    check("休市心跳间隔<健康断流阈值(防假告警)", hb_sec > 0 and hb_sec / 60 < 20 and "age > 20" in mon_src, f"hb={hb_sec}s")
    check("批次不写journal", not (ws.STATE_DIR / "weekend_sim.jsonl").exists() or rec["ts"] not in (ws.STATE_DIR / "weekend_sim.jsonl").read_text(encoding="utf-8"))
    print(f"=== weekend_sim {len(FAILS)} 失败 ===")
    sys.exit(1 if FAILS else 0)


if __name__ == "__main__":
    main()