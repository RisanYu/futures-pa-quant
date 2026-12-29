"""自改进循环 harness：测试→记录→回归告警→（人工/智能体改进）→再测试。

每轮运行：编译 + 执行层状态机 + 故障注入 + 场景回放 + 闸门分级 sanity + 盈利证据门槛。
结果追加 state/self_improve_log.jsonl，最新一轮写 self_improve_latest.json；
相对上一轮出现新增失败 → QQ 告警（回归）。弱点清单（失败项+证据缺口）供下一轮改进选题。
用法：python self_improve.py [--round N] [--no-alert]
"""
from __future__ import annotations

import argparse
import json
import subprocess
import sys
from datetime import datetime

from workflow.settings import PYTHON, ROOT, STATE_DIR

SUITES = [
    ("compile", [PYTHON, "-X", "utf8", "-m", "py_compile",
                 "workflow/nodes.py", "workflow/risk.py", "workflow/executor.py", "workflow/guardian.py",
                 "workflow/integrity.py", "workflow/store.py", "workflow/sources.py", "workflow/contracts.py",
                 "workflow/ablation.py", "workflow/rollout.py", "workflow/entry_plan.py", "workflow/position_mgmt.py", "run_workflow.py", "run_guardian.py", "watchdog.py"]),
    ("executor", [PYTHON, "-u", "-X", "utf8", "tests/test_executor.py"]),
    ("state_machine", [PYTHON, "-u", "-X", "utf8", "tests/test_state_machine.py"]),
    ("fault_injection", [PYTHON, "-u", "-X", "utf8", "tests/test_fault_injection.py"]),
    ("scenarios", [PYTHON, "-u", "-X", "utf8", "tests/test_scenarios.py"]),
    ("llm_role", [PYTHON, "-u", "-X", "utf8", "tests/test_llm_role.py"]),
    ("parallel", [PYTHON, "-u", "-X", "utf8", "tests/test_parallel.py"]),
    ("leverage", [PYTHON, "-u", "-X", "utf8", "tests/test_leverage.py"]),
    ("scorecard", [PYTHON, "-u", "-X", "utf8", "tests/test_scorecard.py"]),
    ("governor", [PYTHON, "-u", "-X", "utf8", "tests/test_governor.py"]),
    ("entry_plan", [PYTHON, "-u", "-X", "utf8", "tests/test_entry_plan.py"]),
    ("position_mgmt", [PYTHON, "-u", "-X", "utf8", "tests/test_position_mgmt.py"]),
    ("manager_fallback", [PYTHON, "-u", "-X", "utf8", "tests/test_manager_fallback.py"]),
    ("tail_source", [PYTHON, "-u", "-X", "utf8", "tests/test_tail_source.py"]),
    ("risk_cap", [PYTHON, "-u", "-X", "utf8", "tests/test_risk_cap.py"]),
    ("floor_ratchet", [PYTHON, "-u", "-X", "utf8", "tests/test_floor_ratchet.py"]),
    ("benchmark", [PYTHON, "-u", "-X", "utf8", "tests/test_benchmark.py"]),
    ("engine_invariance", [PYTHON, "-u", "-X", "utf8", "tests/test_engine_invariance.py"]),
    ("weekend_sim", [PYTHON, "-u", "-X", "utf8", "tests/test_weekend_sim.py"]),
    ("gap_guard", [PYTHON, "-u", "-X", "utf8", "tests/test_gap_guard.py"]),
    ("rescue_conflict", [PYTHON, "-u", "-X", "utf8", "tests/test_rescue_conflict.py"]),
    ("rollover", [PYTHON, "-u", "-X", "utf8", "tests/test_rollover.py"]),
    ("factor_source", [PYTHON, "-u", "-X", "utf8", "tests/test_factor_source.py"]),
    ("vol_regime", [PYTHON, "-u", "-X", "utf8", "tests/test_vol_regime.py"]),
    ("pa_decision", [PYTHON, "-u", "-X", "utf8", "tests/test_pa_decision.py"]),
    ("pa_reversal", [PYTHON, "-u", "-X", "utf8", "tests/test_pa_reversal.py"]),
    ("token_accounting", [PYTHON, "-u", "-X", "utf8", "tests/test_token_accounting.py"]),
    ("llm_pause", [PYTHON, "-u", "-X", "utf8", "tests/test_llm_pause.py"]),
    ("night_session", [PYTHON, "-u", "-X", "utf8", "tests/test_night_session.py"]),
    ("clone_bootstrap", [PYTHON, "-u", "-X", "utf8", "tests/test_clone_bootstrap.py"]),
    ("alpha_diagnostic", [PYTHON, "-u", "-X", "utf8", "alpha_diagnostic.py", "--days", "30"]),
    ("audit", [PYTHON, "-u", "-X", "utf8", "decision_audit.py"]),
    ("loss_review", [PYTHON, "-u", "-X", "utf8", "loss_review.py"]),
    ("loss_review_test", [PYTHON, "-u", "-X", "utf8", "tests/test_loss_review.py"]),
    ("profit_evidence", [PYTHON, "-u", "-X", "utf8", "profit_evidence.py"]),
]


def run_suite(name, cmd) -> dict:
    proc = subprocess.run(cmd, cwd=ROOT, capture_output=True, text=True, timeout=600,
                          creationflags=subprocess.CREATE_NO_WINDOW)
    out = (proc.stdout or "") + (proc.stderr or "")
    fails = [l.strip() for l in out.splitlines() if l.strip().startswith("[FAIL]")]
    return {"suite": name, "rc": proc.returncode, "fails": fails, "tail": out.strip().splitlines()[-3:]}


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--round", type=int, default=None)
    ap.add_argument("--no-alert", action="store_true")
    args = ap.parse_args()
    STATE_DIR.mkdir(parents=True, exist_ok=True)
    log_path = STATE_DIR / "self_improve_log.jsonl"
    prev = None
    try:
        lines = log_path.read_text(encoding="utf-8").splitlines()
        prev = json.loads(lines[-1]) if lines else None
    except (OSError, json.JSONDecodeError):
        prev = None
    rnd = args.round or ((prev or {}).get("round", 0) + 1)

    results = [run_suite(n, c) for n, c in SUITES]
    failed = {r["suite"]: r["fails"] for r in results if r["rc"] != 0 or r["fails"]}
    prev_failed = set((prev or {}).get("failed", {}).keys())
    regressions = sorted(set(failed.keys()) - prev_failed)

    evidence = {}
    try:
        evidence = json.loads((STATE_DIR / "profit_evidence.json").read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        pass
    weaknesses = [f"{s}: {f}" for s, fs in failed.items() for f in fs] + [f"证据缺口: {g}" for g in evidence.get("缺口", [])]
    try:
        import loss_review

        weaknesses += [f"亏损重复缺陷: {k}×{v}" for k, v in loss_review.build().get("未修复重复", {}).items()]
    except Exception:  # noqa: BLE001
        pass

    record = {
        "round": rnd, "ts": datetime.now().isoformat(timespec="seconds"),
        "results": results, "failed": failed, "regressions": regressions,
        "weaknesses": weaknesses, "verdict": evidence.get("判定"),
    }
    with open(log_path, "a", encoding="utf-8") as out:
        out.write(json.dumps(record, ensure_ascii=False) + "\n")
    (STATE_DIR / "self_improve_latest.json").write_text(json.dumps(record, ensure_ascii=False, indent=2), encoding="utf-8")
    (STATE_DIR / f"self_improve_{datetime.now():%Y%m%d}.done").write_text(record["ts"], encoding="utf-8")

    print(f"=== 自改进 round {rnd} ===")
    for r in results:
        print(f"[{'OK' if r['rc'] == 0 and not r['fails'] else 'FAIL'}] {r['suite']} rc={r['rc']} fails={len(r['fails'])}")
    print("回归:", regressions or "无")
    print("弱点/改进选题:", weaknesses or "无")
    print("盈利判定:", evidence.get("判定"))
    if regressions and not args.no_alert:
        from workflow import notify

        notify.emit("alert", f"【自改进回归】round {rnd} 新增失败：{', '.join(regressions)}")
    sys.exit(1 if failed else 0)


if __name__ == "__main__":
    main()
