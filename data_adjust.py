"""CLI：坏点清洗 + 主力换月比例后复权的便捷入口（核心在 workflow/data_quality.py）。

用法：python data_adjust.py [--apply]
"""
from __future__ import annotations

import argparse

from workflow import data_quality


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--apply", action="store_true")
    args = ap.parse_args()
    out = data_quality.apply_all(apply=args.apply)
    for code, rep in out["codes"].items():
        print(f"{code:3} 坏点{rep['bad_dropped']} 换月{rep['rollovers']} 复权后最大跳空{rep['max_gap_after_pct']}% "
              f"60日最大+{rep['max_up60_pct']}/-{abs(rep['max_dn60_pct'])}%")
    print("报告:", data_quality.REPORT_PATH)


if __name__ == "__main__":
    main()