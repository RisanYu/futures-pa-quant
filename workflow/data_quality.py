"""历史数据质量管线：坏点清洗 + 主力换月比例后复权（幂等，供回填/每日同步/CLI 共用）。

raw 真源 = DATA_DIR/{code}_D1_raw.parquet；DB 的 D1 = 复权后序列（src 保持 sina，复权是变换非异源）。
每日 sync_daily 拉到新 raw bar 后调用 apply_all()：raw 备份 + 新 bar → 复权 → 写回 raw/parquet/DB。
"""
from __future__ import annotations

import json
from datetime import datetime

import pandas as pd

from .contracts import limit_pct
from .risk import BY_CODE
from .settings import DATA_DIR, ROOT, STATE_DIR

REPORT_PATH = ROOT / "docs" / "data_quality.json"


def adjust(df: pd.DataFrame, lim: float) -> tuple[pd.DataFrame, dict]:
    df = df.sort_values("time").reset_index(drop=True).copy()
    prev_c = df["close"].shift(1)
    next_c = df["close"].shift(-1)
    bad = ((df["close"] / prev_c - 1).abs() > 0.5) & ((next_c / df["close"] - 1).abs() > 0.5)
    bad_ts = df.loc[bad, "time"].tolist()
    df = df.loc[~bad].reset_index(drop=True)
    gap = df["open"] / df["close"].shift(1) - 1
    roll = gap.abs() > (lim + 0.005)
    ratio = (df["open"] / df["close"].shift(1)).where(roll, 1.0).fillna(1.0)
    suffix = ratio.iloc[::-1].cumprod().iloc[::-1]
    factor = suffix.shift(-1).fillna(1.0)
    for col in ("open", "high", "low", "close"):
        df[col] = df[col] * factor
    gap_after = (df["open"] / df["close"].shift(1) - 1).abs()
    roll60 = df["close"] / df["close"].shift(60) - 1
    episodes = []
    for idx in roll60.nlargest(2).index.tolist() + roll60.nsmallest(2).index.tolist():
        episodes.append({"end": datetime.fromtimestamp(int(df["time"].iloc[idx])).strftime("%Y-%m-%d"),
                         "move60_pct": round(float(roll60.loc[idx]) * 100, 1)})
    rep = {
        "bad_dropped": len(bad_ts), "bad_ts": [int(t) for t in bad_ts], "rollovers": int(roll.sum()),
        "max_gap_after_pct": round(float(gap_after.max()) * 100, 2),
        "max_up60_pct": round(float(roll60.max()) * 100, 1), "max_dn60_pct": round(float(roll60.min()) * 100, 1),
        "episodes": episodes, "bars": len(df),
    }
    return df, rep


def raw_plus_new(code: str, raw_backup: pd.DataFrame | None, db_df: pd.DataFrame | None, fetched: pd.DataFrame | None = None) -> pd.DataFrame:
    """组装 raw：raw 备份 + 任何比备份更新的 raw 行（DB 新行或 fetch 结果）。"""
    parts = [p for p in (raw_backup, fetched) if p is not None and len(p)]
    if parts:
        raw = pd.concat(parts, ignore_index=True).drop_duplicates(subset=["time"], keep="last")
    else:
        raw = pd.DataFrame(columns=["time", "open", "high", "low", "close", "tick_volume"])
    if raw_backup is not None and len(raw_backup) and db_df is not None:
        newer = db_df[db_df["time"] > raw_backup["time"].max()].rename(columns={"volume": "tick_volume"})
        if len(newer):
            raw = pd.concat([raw, newer], ignore_index=True).drop_duplicates(subset=["time"], keep="last")
    if raw.empty and db_df is not None:
        raw = db_df.rename(columns={"volume": "tick_volume"})
    return raw.sort_values("time").reset_index(drop=True)


def apply_all(apply: bool = True, fetched: dict | None = None) -> dict:
    from . import store

    fetched = fetched or {}
    report = {}
    for code in BY_CODE:
        path = DATA_DIR / f"{code}_D1.parquet"
        raw_path = DATA_DIR / f"{code}_D1_raw.parquet"
        raw_backup = pd.read_parquet(raw_path) if raw_path.exists() else None
        db_df = store.load_candles(code, "D1")
        raw = raw_plus_new(code, raw_backup, db_df, fetched.get(code))
        if raw is None or raw.empty:
            continue
        df, rep = adjust(raw, limit_pct(code))
        report[code] = rep
        if apply:
            raw.to_parquet(raw_path, index=False)
            df.to_parquet(path, index=False)
            with store.db() as conn:
                if rep["bad_ts"]:
                    conn.executemany("DELETE FROM candles WHERE code=? AND tf='D1' AND ts=?",
                                     [(code, t) for t in rep["bad_ts"]])
            store.upsert_candles(code, "D1", df, src="sina")
    out = {"ts": datetime.now().isoformat(timespec="seconds"),
           "caliber": "主力连续+坏点清洗+换月比例后复权", "codes": report}
    REPORT_PATH.parent.mkdir(parents=True, exist_ok=True)
    REPORT_PATH.write_text(json.dumps(out, ensure_ascii=False, indent=1), encoding="utf-8")
    return out