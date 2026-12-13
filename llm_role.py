"""LLM 角色人工管理：查看 / 人工批准回升（唯一回升路径）。降级由消融自动单向触发。

用法：
    python llm_role.py --show
    python llm_role.py --promote --by 你的名字 --reason "理由"   # 人工批准回升，留审计
阈值（ABLATION_MIN_PAIRS/ABLATION_EDGE_MAX/指标/窗口）锁定在 workflow/ablation.py 常量，
修改须走 git 提交（提交即审计）；本 CLI 不提供热改阈值入口。
"""
from __future__ import annotations

import argparse
import json

from workflow import ablation
from workflow.settings import STATE_DIR


def main() -> None:
    ap = argparse.ArgumentParser(description="LLM 角色管理（单向降级/人工回升）")
    ap.add_argument("--show", action="store_true")
    ap.add_argument("--promote", action="store_true", help="人工批准回升到信号层")
    ap.add_argument("--by", help="批准人")
    ap.add_argument("--reason", help="批准理由")
    args = ap.parse_args()
    if args.promote:
        if not args.by or not args.reason:
            raise SystemExit("--promote 必须提供 --by 与 --reason（审计要求）")
        print(json.dumps(ablation.human_promote(args.by, args.reason), ensure_ascii=False))
        return
    rec = ablation.llm_role_recommendation()
    print(json.dumps({"当前角色": ablation.effective_role(), "建议": rec,
                      "阈值": {"min_pairs": ablation.ABLATION_MIN_PAIRS, "edge_max": ablation.ABLATION_EDGE_MAX,
                               "metric": ablation.ROLE_METRIC, "window": ablation.ROLE_WINDOW}},
                     ensure_ascii=False, indent=1))
    audit = STATE_DIR / "llm_role_audit.jsonl"
    if audit.exists():
        print("--- 审计 ---")
        print(audit.read_text(encoding="utf-8"))


if __name__ == "__main__":
    main()