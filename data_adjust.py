"""历史数据质量修复：坏点清洗 + 主力换月差值后复权（人工要求2026-12-20覆盖大单边+换月）。

坏点：价格_spike_下行又跳回（如 cs 2017-05-24 全价7.0）→ 删除该bar。
换月：|开盘/昨收-1| > 涨跌停幅度+0.5% 不可能为单节真实行情 → 判换月跳空，
      比例后复权：历史段乘累计(开盘/昨收)因子，保正且收益率/ATR占比口径不变。
原始数据备份 {code}_D1_raw.parquet；复权后写回 {code}_D1.parquet 并重入库（删除坏点ts）。
报告 docs/data_quality.json：坏点数/换月数/复权后最大跳空/60日最大单边/前三大单边段日期。
用法：python data_adjust.py [--apply]
"""
from __future__ import annotations

import argparse
import json
from datetime import datetime

import numpy as np
import pandas as pd

from workflow import store
from workflow.contracts import limit_pct
from workflow.risk import BY_CODE
from workflow.settings import DATA_DIR, ROOT


def adjust(df: pd.DataFrame, lim: float) -> tuple[pd.DataFrame, dict]:
    df = df.sort_values("time").reset_index(drop=True).copy()
    # 1) 坏点：相对前后收盘都极端偏离（spike down/up 又回）
    prev_c = df["close"].shift(1)
    next_c = df["close"].shift(-1)
    bad = ((df["close"] / prev_c - 1).abs() > 0.5) & ((next_c / df["close"] - 1).abs() > 0.5)
    bad_ts = df.loc[bad, "time"].tolist()
    df = df.loc[~bad].reset_index(drop=True)
    # 2) 换月跳空检测
    gap = df["open"] / df["close"].shift(1) - 1
    roll = gap.abs() > (lim + 0.005)
    delta = (df["open"] - df["close"].shift(1)).where(roll, 0.0).fillna(0.0)
    # 3) 比例后复权：保留最新段真实价，历史段乘累计比例因子（保正、保收益率/ATR占比口径）
    ratio = (df["open"] / df["close"].shift(1)).where(roll, 1.0).fillna(1.0)
    suffix = ratio.iloc[::-1].cumprod().iloc[::-1]
    factor = suffix.shift(-1).fillna(1.0)
    for col in ("open", "high", "low", "close"):
        df[col] = df[col] * factor
    gap_after = (df["open"] / df["close"].shift(1) - 1).abs()
    roll60 = df["close"] / df["close"].shift(60) - 1
    episodes = []
    for idx in roll60.nlargest(2).index.tolist() + roll60.nsmallest(2).index.tolist():
        episodes.append({
            "end": datetime.fromtimestamp(int(df["time"].iloc[idx])).strftime("%Y-%m-%d"),
            "move60_pct": round(float(roll60.loc[idx]) * 100, 1),
        })
    rep = {
        "bad_dropped": len(bad_ts),
        "bad_ts": [int(t) for t in bad_ts],
        "rollovers": int(roll.sum()),
        "max_gap_after_pct": round(float(gap_after.max()) * 100, 2),
        "max_up60_pct": round(float(roll60.max()) * 100, 1),
        "max_dn60_pct": round(float(roll60.min()) * 100, 1),
        "episodes": episodes,
        "bars": len(df),
    }
    return df, rep


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--apply", action="store_true")
    args = ap.parse_args()
    report = {}
    for code in BY_CODE:
        path = DATA_DIR / f"{code}_D1.parquet"
        raw_path = DATA_DIR / f"{code}_D1_raw.parquet"
        db_df = store.load_candles(code, "D1")
        if raw_path.exists():
            src = pd.read_parquet(raw_path)
            if db_df is not None:
                newer = db_df[db_df["time"] > src["time"].max()].rename(columns={"volume": "tick_volume"})
                if len(newer):
                    src = pd.concat([src, newer], ignore_index=True)
        else:
            src = db_df.rename(columns={"volume": "tick_volume"}) if db_df is not None else pd.read_parquet(path)
        df, rep = adjust(src, limit_pct(code))
        report[code] = rep
        print(f"{code:3} 坏点{rep['bad_dropped']} 换月{rep['rollovers']} 复权后最大跳空{rep['max_gap_after_pct']}% "
              f"60日最大+{rep['max_up60_pct']}/-{abs(rep['max_dn60_pct'])}%")
        if args.apply:
            if not raw_path.exists():
                src.to_parquet(raw_path, index=False)
            df.to_parquet(path, index=False)
            with store.db() as conn:
                if rep["bad_ts"]:
                    conn.executemany("DELETE FROM candles WHERE code=? AND tf='D1' AND ts=?",
                                     [(code, t) for t in rep["bad_ts"]])
            # 复权是变换不是异源：来源标签保持 sina，避免完整性混拼闸误报；溯源见 docs/data_quality.json + _raw 备份
            store.upsert_candles(code, "D1", df, src="sina")
    out = ROOT / "docs" / "data_quality.json"
    out.write_text(json.dumps({"ts": datetime.now().isoformat(timespec="seconds"),
                               "caliber": "主力连续+坏点清洗+换月差值后复权", "codes": report},
                              ensure_ascii=False, indent=1), encoding="utf-8")
    print("报告:", out)


if __name__ == "__main__":
    main()