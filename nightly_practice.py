"""夜间 AI 练习（参考架构的「自我进化」）：抽历史窗口让 PA 离线重做决策，对照真实后续走势打分。

不碰实盘增量缓存（save_last=False），不占用盘中时段；每晚限量场景控制 token。
练习结果写入中央库 practice 表，供复盘页热力图聚合。
结束后自动接续夜间因子挖掘。

用法：
    python nightly_practice.py                 默认 8 个场景
    python nightly_practice.py --scenarios 12  自定义场景数
"""
from __future__ import annotations

import argparse
import random
import subprocess
from datetime import datetime

import pandas as pd

from workflow import market_data as md, pa_bridge, review, store
from workflow.llm import build_llm
from workflow.settings import DATA_DIR, PA_ANALYSIS_BARS, PYTHON, ROOT, STATE_DIR, UNIVERSE

NAMES = {v.code: v.name for v in UNIVERSE}


def pick_scenarios(count: int, horizon: int, seed: int) -> list[tuple]:
    rng = random.Random(seed)
    codes = [v.code for v in UNIVERSE]
    rng.shuffle(codes)
    picks = []
    rounds = 0
    while len(picks) < count and rounds < 4:
        for code in codes:
            if len(picks) >= count:
                break
            df = pd.read_parquet(DATA_DIR / f"{code}_D1.parquet")
            lo, hi = PA_ANALYSIS_BARS + 5, len(df) - horizon - 1
            if hi <= lo:
                continue
            t = rng.randint(lo, hi)
            picks.append((code, df, t))
        rounds += 1
    return picks


def run_scenario(llm, code: str, df: pd.DataFrame, t: int, horizon: int, compact: bool = False) -> dict:
    from workflow.risk import BY_CODE

    inst = BY_CODE[code]
    hist = df.iloc[: t + 1]
    bars = md.pa_bars(hist, PA_ANALYSIS_BARS)
    if compact:
        dec = pa_bridge.analyze_compact(llm, code, NAMES[code], bars, timeframe="1d")
    else:
        dec = pa_bridge.analyze_one(llm, code, NAMES[code], bars, timeframe="1d", save_last=False)
    ref = float(df["close"].iloc[t])
    ahead = df.iloc[t + 1 : t + 1 + horizon]
    fb = [(float(r.open), float(r.high), float(r.low), float(r.close)) for r in ahead.itertuples()]
    usage = dec.usage or {}
    tokens = int(usage.get("prompt_tokens", 0)) + int(usage.get("completion_tokens", 0))
    row = {
        "ts": datetime.now().isoformat(timespec="seconds"),
        "code": code, "name": NAMES[code], "tf": "D1",
        "scenario_ts": int(df["time"].iloc[t]), "ref_price": ref,
        "direction": dec.direction, "order_type": dec.order_type, "confidence": dec.trade_confidence,
        "entry": dec.entry_price, "stop": dec.stop_loss, "target": dec.take_profit,
        "reason": (dec.reasoning or "")[:280], "tokens": tokens, "usage": usage,
        "exit_price": None, "exit_kind": None, "pnl": None, "mfe": None, "mae": None, "bars_held": None,
    }
    if dec.error or not fb:
        row["exit_kind"] = "分析失败" if dec.error else "无后续K线"
        return row
    if dec.order_type == "等待":
        row["exit_kind"] = "熔断"
        return row
    sign = 1 if dec.direction == "long" else -1 if dec.direction == "short" else 0
    if sign:
        row["mfe"] = round(max(sign * (h - ref) for _, h, _, _ in fb) * inst.multiplier, 1)
        row["mae"] = round(min(sign * (l - ref) for _, _, l, _ in fb) * inst.multiplier, 1)
    if sign and dec.order_type in review.TRADE_TYPES:
        stop = dec.stop_loss if dec.stop_loss else ref * (1 - sign * 0.02)
        target = dec.take_profit
        if dec.order_type == "限价单" and dec.entry_price:
            entry = float(dec.entry_price)
            o, h, l, _ = fb[0]
            if not ((l <= entry) if sign > 0 else (h >= entry)):
                row.update(exit_kind="未成交", pnl=0.0, bars_held=0)
                return row
        else:
            entry = ref + sign * inst.price_tick
        px, kind, pnl, held = review._forward(sign, entry, stop, target, fb, inst)
        row.update(exit_price=round(px, 2), exit_kind=kind, pnl=round(pnl, 1), bars_held=held)
    else:
        row["exit_kind"] = "不下单"
        row["pnl"] = 0.0
    return row


def main() -> None:
    parser = argparse.ArgumentParser(description="夜间 AI 练习：历史窗口离线重做决策并打分")
    parser.add_argument("--scenarios", type=int, default=8, help="每晚练习场景数（控制 token）")
    parser.add_argument("--horizon", type=int, default=10, help="评估后续K线根数")
    parser.add_argument("--no-mine", action="store_true", help="结束后不接续因子挖掘")
    parser.add_argument("--force", action="store_true", help="忽略当日已练习标记（补跑/重跑用）")
    args = parser.parse_args()

    STATE_DIR.mkdir(parents=True, exist_ok=True)
    marker = STATE_DIR / f"practice_{datetime.now():%Y%m%d}.done"
    if marker.exists() and not args.force:
        print("今天已练习过，退出", flush=True)
        return
    store.init_db()
    seed = int(datetime.now().strftime("%Y%m%d"))
    picks = pick_scenarios(args.scenarios, args.horizon, seed)
    print(f"夜间 AI 练习开始：{len(picks)} 个场景，评估窗口 {args.horizon} 根日线", flush=True)
    llm = build_llm()
    from workflow.llm import build_local_llm

    local_llm = build_local_llm()
    prompt = completion = cached = 0
    wins = losses = 0
    for code, df, t in picks:
        row = run_scenario(llm, code, df, t, args.horizon)
        store.insert_practice(row)
        if local_llm is not None:
            try:
                lrow = run_scenario(local_llm, code, df, t, args.horizon, compact=True)
                store.insert_practice(lrow, kind="local")
            except Exception as exc:  # noqa: BLE001
                print(f"[本地练习] {code} 失败：{exc}", flush=True)
        try:
            from workflow import ablation

            ablation.record_baseline(code, int(df["time"].iloc[t]), args.horizon)  # 同场景无LLM基线，供消融
        except Exception as exc:  # noqa: BLE001
            print(f"[基线] {code} 记录失败：{exc}", flush=True)
        usage = row.get("usage") or {}
        prompt += int(usage.get("prompt_tokens", 0))
        completion += int(usage.get("completion_tokens", 0))
        cached += int(usage.get("cached_prompt_tokens", 0))
        d = datetime.fromtimestamp(row["scenario_ts"]).strftime("%Y-%m-%d")
        print(
            f"[练习] {row['name']} {d} {row['direction'] or '观望'} {row['order_type']} "
            f"→ {row['exit_kind']} 盈亏 {row['pnl']} 元（{row['tokens']} tokens）",
            flush=True,
        )
        if row["pnl"] is not None and row["exit_kind"] not in ("不下单", "未成交"):
            wins += row["pnl"] > 0
            losses += row["pnl"] <= 0
    trades = wins + losses
    cost = ((prompt - cached) * 1.0 + cached * 0.02 + completion * 4.0) / 1_000_000
    from workflow import token_cost

    token_cost.record_cycle(prompt, completion, cached, "practice")
    print(f"练习完成：{trades} 笔假设交易，胜 {wins} 负 {losses}；token 输入 {prompt:,}（缓存 {cached:,}）输出 {completion:,}，空闲价约 {cost:.2f} 元（已计入摩擦成本）", flush=True)
    marker.write_text(datetime.now().isoformat(timespec="seconds"), encoding="utf-8")

    if not args.no_mine:
        with open(STATE_DIR / "nightly_mine.log", "a", encoding="utf-8") as mine_log:
            subprocess.Popen(
                [PYTHON, "-X", "utf8", str(ROOT / "nightly_mine.py")],
                cwd=ROOT, stdout=mine_log, stderr=subprocess.STDOUT,
                creationflags=subprocess.DETACHED_PROCESS | subprocess.CREATE_NEW_PROCESS_GROUP | subprocess.CREATE_NO_WINDOW,
            )
        print("已接续夜间因子挖掘", flush=True)


if __name__ == "__main__":
    main()
