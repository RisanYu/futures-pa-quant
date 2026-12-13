"""回测检验门槛：用 AlphaMaster 自带 run_backtest.py 做含手续费/滑点的历史回测。

只有 净收益>0 且 索提诺>0 且 交易次数>=min_trades 的策略才允许出信号。
指标写入 alpha_work/metrics_{code}.json，供工作流读取。

用法：
    python validate_factors.py                检验全部品种
    python validate_factors.py --symbols m,ma 只检验指定品种
    python validate_factors.py --min-trades 30 提高交易次数门槛
"""
from __future__ import annotations

import argparse
import json
import re
import subprocess
import tempfile
from pathlib import Path

import pandas as pd

from workflow.settings import ALPHA_REPO, ALPHA_WORK_DIR, DATA_DIR, PYTHON, ROOT, UNIVERSE

OOS_SPLIT = 0.7      # 前 70% 视为训练期，最后 30% 做样本外
OOS_MIN_TRADES = 10  # 样本外交易数下限，太少不做数

ROW = re.compile(
    r"^\s*(\S+)\s+([+-]?\d+\.\d+)\s+([+-]?\d+\.\d+)\s+([+-]?\d+\.\d+)\s+(\S+)\s+(\d+)\s+([\d.]+)%\s+([\d.]+)h",
    re.M,
)


def _run_backtest(strategy: Path, data: Path) -> dict | None:
    process = subprocess.run(
        [PYTHON, "-X", "utf8", "run_backtest.py", "--strategy-file", str(strategy), "--data-file", str(data)],
        cwd=ALPHA_REPO, capture_output=True, text=True, encoding="utf-8", timeout=900,
    )
    match = ROW.search(process.stdout or "")
    if not match:
        return None
    return {
        "total_return": float(match.group(2)),
        "sharpe": float(match.group(3)),
        "sortino": float(match.group(4)),
        "n_trades": int(match.group(6)),
        "win_rate": float(match.group(7)) / 100,
    }


def validate(code: str, min_trades: int) -> dict | None:
    strategy = ALPHA_WORK_DIR / "strategies" / f"best_{code}.json"
    data = DATA_DIR / f"{code}_D1.parquet"
    if not strategy.exists() or not data.exists():
        return None
    metrics = _run_backtest(strategy, data)
    if metrics is None:
        return None
    # 样本外：只用最后 30% 数据回测
    df = pd.read_parquet(data)
    oos_df = df.iloc[int(len(df) * OOS_SPLIT):].reset_index(drop=True)
    with tempfile.TemporaryDirectory() as tmp:
        oos_dir = Path(tmp) / code
        oos_dir.mkdir()
        oos_path = oos_dir / f"{code}_D1.parquet"
        oos_df.to_parquet(oos_path, index=False)
        oos = _run_backtest(strategy, oos_path)
    metrics["oos"] = oos
    passed_full = metrics["total_return"] > 0 and metrics["sortino"] > 0 and metrics["n_trades"] >= min_trades
    passed_oos = bool(oos) and oos["total_return"] > 0 and oos["n_trades"] >= OOS_MIN_TRADES
    metrics["passed_full"] = passed_full
    metrics["passed_oos"] = passed_oos
    metrics["passed"] = passed_full and passed_oos
    (ALPHA_WORK_DIR / f"metrics_{code}.json").write_text(json.dumps(metrics, ensure_ascii=False, indent=2), encoding="utf-8")
    return metrics


def main() -> None:
    parser = argparse.ArgumentParser(description="因子策略回测检验（全样本 + 样本外双门槛）")
    parser.add_argument("--symbols", help="逗号分隔品种代码")
    parser.add_argument("--min-trades", type=int, default=20)
    args = parser.parse_args()
    wanted = set(args.symbols.split(",")) if args.symbols else None

    print(f"{'品种':6s} {'全样收益':>9} {'全样夏普':>8} {'OOS收益':>9} {'OOS夏普':>8} {'OOS交易':>7}  结论")
    passed = 0
    total = 0
    for variety in UNIVERSE:
        if wanted and variety.code not in wanted:
            continue
        metrics = validate(variety.code, args.min_trades)
        total += 1
        if metrics is None:
            print(f"{variety.name:6s} {'—':>9} {'—':>8} {'—':>9} {'—':>8} {'—':>7}  无策略或回测失败")
            continue
        passed += metrics["passed"]
        oos = metrics.get("oos") or {}
        print(
            f"{variety.name:6s} {metrics['total_return']:+9.3f} {metrics['sharpe']:+8.3f} "
            f"{oos.get('total_return', float('nan')):+9.3f} {oos.get('sharpe', float('nan')):+8.3f} "
            f"{oos.get('n_trades', 0):7d}  {'采用' if metrics['passed'] else '不采用'}"
        )
    print(f"\n通过双门槛: {passed}/{total}")


if __name__ == "__main__":
    main()
