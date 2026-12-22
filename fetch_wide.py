"""全品种历史数据拉取：新浪主力连续 85 品种日线全历史 → F:/量化交易/data/parquet_wide/。

输出 outputs/wide_data_report.json（品种/年数/根数/起止）。免费源只有日线、MB 级；100GB 不存在于公开接口。
用法：python fetch_wide.py
"""
from __future__ import annotations

import json
import time
from pathlib import Path

import pandas as pd

from workflow.settings import DATA_DIR, ROOT

WIDE_DIR = DATA_DIR.parent / "parquet_wide"


def main() -> None:
    import akshare as ak

    from workflow import market_data as md

    WIDE_DIR.mkdir(parents=True, exist_ok=True)
    lst = ak.futures_display_main_sina()
    report = {}
    total = 0
    for i, row in lst.iterrows():
        sym = str(row["symbol"]).strip()
        name = str(row["name"]).strip()
        code = sym[:-1].lower() if sym.endswith("0") else sym.lower()
        out = WIDE_DIR / f"{code}_D1.parquet"
        if out.exists():
            try:
                df = pd.read_parquet(out)
                report[code] = {"name": name, "sina": sym, "bars": len(df), "skip": True}
                total += len(df)
                continue
            except OSError:
                pass
        try:
            df = md.fetch_daily(sym)
            if df is None or len(df) < 200:
                report[code] = {"name": name, "sina": sym, "bars": 0, "skip": False}
                continue
            df.to_parquet(out, index=False)
            t0 = pd.to_datetime(int(df["time"].iloc[0]), unit="s").strftime("%Y-%m-%d")
            t1 = pd.to_datetime(int(df["time"].iloc[-1]), unit="s").strftime("%Y-%m-%d")
            report[code] = {"name": name, "sina": sym, "bars": len(df), "start": t0, "end": t1, "skip": False}
            total += len(df)
            print(f"[{i+1}/{len(lst)}] {code} {name} {len(df)}根 {t0}→{t1}", flush=True)
        except Exception as exc:  # noqa: BLE001
            report[code] = {"name": name, "sina": sym, "error": str(exc)[:80], "skip": False}
            print(f"[{i+1}/{len(lst)}] {code} 失败 {exc}", flush=True)
        time.sleep(0.35)
    (ROOT / "outputs" / "wide_data_report.json").write_text(json.dumps({"codes": report, "total_bars": total}, ensure_ascii=False, indent=1), encoding="utf-8")
    ok = sum(1 for r in report.values() if r.get("bars", 0) >= 200)
    print(f"DONE 品种可用 {ok}/{len(report)} 总根数 {total}", flush=True)


if __name__ == "__main__":
    main()