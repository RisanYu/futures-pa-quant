"""全链路只读审计：把"为什么没成交/为什么成交"逐层对照，区分真 bug 与正确拒绝。

不写任何交易状态；只读库/状态文件/进程表。发现 [BUG] 退出码 1，供自改进循环收录。
用法：python decision_audit.py [--date 2026-12-15]
"""
from __future__ import annotations

import argparse
import json
import subprocess
from datetime import datetime, timedelta
from pathlib import Path

from workflow import store, token_cost
from workflow import contracts as _contracts
from workflow.risk import BY_CODE, make_broker, gap_unsafe
from workflow.settings import STATE_DIR

BUGS: list[str] = []
WARNS: list[str] = []
OKS: list[str] = []


def bug(msg):
    BUGS.append(msg)
    print(f"[BUG] {msg}")


def warn(msg):
    WARNS.append(msg)
    print(f"[WARN] {msg}")


def ok(msg):
    OKS.append(msg)
    print(f"[OK] {msg}")


def _signed_lots_at(code: str, ts: str) -> int:
    """按成交流水重建某时刻的带符号持仓手数，用于区分"维持持仓"与"订单丢失"。"""
    lots = 0
    seen = set()
    for f in store.query("SELECT time,action,volume,price FROM fills WHERE code=? AND time<=? ORDER BY time", (code, ts)):
        key = (f["time"], f["action"], f["volume"], f["price"])
        if key in seen:
            continue
        seen.add(key)
        a = f["action"] or ""
        if a.startswith("open_"):
            lots += f["volume"] * (1 if a == "open_long" else -1)
        elif a.startswith("close_"):
            lots -= f["volume"] * (1 if a == "close_long" else -1)
    return lots


def audit_decisions(day: str, hours: float):
    cutoff = (datetime.now() - timedelta(hours=hours)).isoformat(timespec="seconds")
    rows = store.query("SELECT * FROM decisions WHERE ts>=? AND ts>=? ORDER BY id", (day + "T00:00", cutoff))
    if not rows:
        warn(f"{day} 近 {hours:.0f} 小时无决策记录")
        return
    err = [r for r in rows if r["rollout_json"] and '"error"' in (r["rollout_json"] or "")]
    if err:
        bug(f"rollout 报错 {len(err)} 行：{[(r['ts'][11:16], r['name']) for r in err][:6]}")
    else:
        ok(f"rollout 无报错（{len(rows)} 行决策）")
    for r in rows:
        p = json.loads(r["rollout_json"] or "{}")
        if "error" in p:
            continue
        lim, mk = p.get("limit") or {}, p.get("market") or {}
        rec = p.get("建议")
        if "偏差提示" not in p:
            if rec == "限价入场" and (lim.get("期望收益") or 0) <= 0:
                bug(f"{r['ts'][11:16]} {r['name']} 建议限价但EV<=0（建议与EV矛盾）")
            if rec == "立即入场" and (mk.get("期望收益") or 0) <= 0:
                bug(f"{r['ts'][11:16]} {r['name']} 建议立即但EV<=0")
        held = _signed_lots_at(r["code"], r["ts"])
        if rec in ("限价入场", "立即入场") and not r["manager_lots"] and not r["pending_json"] and held == 0:
            warn(f"{r['ts'][11:16]} {r['name']} rollout建议入场但经理未开仓未挂单：{(r['manager_reason'] or '')[:80]}")
        if r["manager_lots"] and not r["pending_json"] and r["manager_lots"] != held:
            fills = store.query("SELECT 1 FROM fills WHERE code=? AND time>=? AND time<=?",
                                (r["code"], r["ts"], (datetime.fromisoformat(r["ts"]) + timedelta(minutes=30)).isoformat(timespec="seconds")))
            if not fills:
                bug(f"{r['ts'][11:16]} {r['name']} 经理给了手数但无成交也无挂单（订单丢失）")
    ok(f"决策一致性检查完成（{len(rows)} 行）")


def audit_money(day: str):
    broker = make_broker()
    fills = store.query("SELECT * FROM fills WHERE time>=? ORDER BY time", (day + "T00:00",))
    # 开仓可能在前一交易日：从全量流水重建持仓开仓费，否则跨日平仓会少扣开仓费（2026-12-21 差1.5元）
    open_fee: dict = {}
    net = 0.0
    for f in store.query("SELECT time,code,action,fee,pnl FROM fills ORDER BY time"):
        a = f["action"] or ""
        if a.startswith("open_"):
            open_fee[f["code"]] = f["fee"] or 0
        elif a.startswith("close_"):
            fee0 = open_fee.pop(f["code"], 0)
            if f["time"] >= day + "T00:00":
                net += (f["pnl"] or 0) - (f["fee"] or 0) - fee0
    ok(f"今日平仓净盈亏 {net:.1f} 元（{len(fills)} 条流水，含双边手续费）")
    blank = [f for f in fills if (f["action"] or "").startswith("close_") and not (f["reason"] or "").strip()]
    if blank:
        bug(f"平仓原因缺失 {len(blank)} 笔：{[(f['time'][11:16], f['code']) for f in blank][:6]}（亏损无法归因）")
    dup = store.query(
        "SELECT time,code,action,COUNT(*) n FROM fills WHERE time>=? GROUP BY time,code,action,volume,price HAVING n>1",
        (day + "T00:00",))
    if dup:
        bug(f"成交流水重复 {len(dup)} 组：{[(d['time'][11:16], d['code'], d['n']) for d in dup][:6]}（盈亏/持仓重建会被算错）")
    from workflow import review
    rt = review.real_trades()
    today_rt = [t for t in rt if (t["close_time"] or "") >= day]
    diff = abs(sum(t["pnl"] for t in today_rt) - net)
    if diff > 1.0:
        bug(f"复盘真实成交净盈亏与流水不一致：差 {diff:.1f} 元")
    else:
        ok("复盘与成交流水同源一致")
    if broker.positions:
        for pos in broker.positions:
            if pos.stop_loss is None:
                bug(f"持仓 {pos.symbol} 缺止损")
            if gap_unsafe(pos.symbol, pos.open_price, broker.equity({})) and _contracts.flat_deadline(datetime.now()):
                warn(f"缺口不安全品种 {pos.symbol} 在收盘保护窗内仍持仓")
    else:
        ok("当前空仓，无持仓风控缺口")


def audit_pending(day: str):
    path = STATE_DIR / "pending_orders.json"
    try:
        pending = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        pending = []
    now = datetime.now().isoformat(timespec="seconds")
    expired = [o for o in pending if o.get("expires_at", "") <= now]
    if expired:
        bug(f"挂单已过期仍留在文件：{[(o['code'], o.get('expires_at')) for o in expired]}")
    else:
        ok(f"挂单文件无过期残留（{len(pending)} 条）")


def audit_data(day: str):
    now = datetime.now().timestamp()
    for code in BY_CODE:
        for tf, max_age in (("1", 600), ("15", 1200)):
            df = store.load_candles(code, tf)
            if df is None or df.empty:
                warn(f"{code} {tf} 无K线")
                continue
            age = now - float(df["time"].iloc[-1])
            if age > max_age and _contracts.in_session(code, datetime.now()):
                warn(f"{code} {tf} 最新K线已 {age / 60:.0f} 分钟前（交易时段内断流）")
            dup = df["time"].duplicated().sum()
            if dup:
                bug(f"{code} {tf} 重复时间戳 {dup} 条")
        d1 = store.load_candles(code, "D1")
        if d1 is None or d1.empty:
            bug(f"{code} 无日线")
    ok("K线时间戳/重复/新鲜度检查完成")


def audit_processes():
    query = ("[Console]::OutputEncoding=[System.Text.Encoding]::UTF8; "
             "Get-CimInstance Win32_Process -Filter \"Name='python.exe' or Name='pythonw.exe' or Name='llama-server.exe'\" | "
             "ForEach-Object { $_.CommandLine }")
    out = subprocess.run(["powershell", "-NoProfile", "-Command", query], capture_output=True, text=True,
                         encoding="utf-8", errors="replace", timeout=90,
                         creationflags=subprocess.CREATE_NO_WINDOW).stdout or ""
    for role in ("run_session.py", "run_guardian.py", "run_health_monitor.py", "run_data_sync.py"):
        n = sum(1 for line in out.splitlines() if role in line)
        if n > 1:
            bug(f"{role} 有 {n} 个实例（重复下单风险）")
        elif n == 0:
            warn(f"{role} 不在运行")
    from workflow.settings import LOCAL_LLM_ENABLED

    if not LOCAL_LLM_ENABLED:
        ok("本地推理已退役(2026-12-19人工批准)，走 DeepSeek")
    elif "llama-server.exe" in out:
        ok("本地推理服务在运行")
    else:
        warn("本地推理服务不在运行（会回退 DeepSeek）")


def audit_token(day: str):
    total = token_cost.today_total()
    lines = 0
    try:
        with open(token_cost.LOG, encoding="utf-8") as fh:
            lines = sum(1 for line in fh if json.loads(line).get("ts", "")[:10] == day)
    except (OSError, json.JSONDecodeError):
        pass
    ok(f"今日 token {total:.2f} 元 / {lines} 笔记账")


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--date", default=datetime.now().strftime("%Y-%m-%d"))
    ap.add_argument("--hours", type=float, default=3.0, help="决策一致性只看近N小时（修复前的历史行不算当前bug）")
    args = ap.parse_args()
    print(f"=== 全链路审计 {args.date}（决策近 {args.hours:.0f}h）===")
    audit_decisions(args.date, args.hours)
    audit_money(args.date)
    audit_pending(args.date)
    audit_data(args.date)
    audit_processes()
    audit_token(args.date)
    print(f"=== 审计结论：BUG {len(BUGS)} / WARN {len(WARNS)} / OK {len(OKS)} ===")
    report = {"date": args.date, "ts": datetime.now().isoformat(timespec="seconds"),
              "bugs": BUGS, "warns": WARNS, "oks": OKS}
    (STATE_DIR / f"audit_{args.date.replace('-', '')}.json").write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
    raise SystemExit(1 if BUGS else 0)


if __name__ == "__main__":
    main()