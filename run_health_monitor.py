"""健康监控 + 自愈：进程存活 / 权益骤降 / 熔断 / 数据断流 → 自动拉起缺失进程 → QQ 推送。

对应参考架构里「容器挂了 / 余额骤降直接发手机」的监控脚本。
每 60 秒自检一轮；发现进程缺失**立即自动拉起**（自愈），拉起成功推"已自愈"，
反复缺失（30分钟3次）或拉起失败才升级人工告警；同一告警 30 分钟内不重复发。
由看门狗拉起常驻；看门狗10分钟巡检作为二层兜底。
"""
from __future__ import annotations

import json
import time
from datetime import datetime, time as clock

from filelock import FileLock, Timeout

import watchdog
from workflow import market_data as md, notify
from workflow.breaker import deepseek
from workflow.calendar import is_trading_day
from workflow.risk import floor_equity, make_broker
from workflow.settings import GUARDIAN_POLL_SECONDS, ROOT, STATE_DIR, UNIVERSE

BASELINE = STATE_DIR / "health_baseline.json"
ALERTS = STATE_DIR / "health_alerts.json"
COOLDOWN = 1800
DROP_PCT = 0.05
DAY_SESSIONS = ((clock(9, 0), clock(11, 30)), (clock(13, 30), clock(15, 0)), (clock(21, 0), clock(23, 0)))


def _in_day_session(t: clock) -> bool:
    return any(s <= t < e for s, e in DAY_SESSIONS)


def _read(path) -> dict:
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return {}


def _write(path, data) -> None:
    path.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")


def in_hours(now: datetime) -> bool:
    t = now.time()
    return is_trading_day(now.date()) and ((clock(8, 45) <= t <= clock(15, 5)) or (clock(20, 45) <= t <= clock(23, 5)))


def checks(now: datetime) -> dict[str, str | None]:
    """返回 {告警key: 告警文案或None}。None 表示该项正常。"""
    out: dict[str, str | None] = {}
    hours = in_hours(now)
    procs = {
        "本地监控3000": ("dashboard\\server.py", None),
        "公网监控8443": ("dashboard\\server.py --public", None),
        "数据同步": ("run_data_sync.py", None),
        "QQ推送": ("qq_bot_adapter.py", None),
    }
    if hours:
        procs["交易时段守护"] = ("run_session.py", None)
        procs["风控守护"] = ("run_guardian.py", None)
    for label, (kw, excl) in procs.items():
        out[f"proc:{label}"] = None if watchdog.running(kw, excl) else f"进程缺失：{label}（看门狗应自动拉起，若持续缺失请检查）"

    breaker = deepseek.status()
    out["breaker"] = f"DeepSeek 熔断开路（连续失败 {breaker['failures']} 次，冷却剩余 {breaker['cooldown_remaining']}s）：{breaker['last_error']}" if breaker["state"] == "open" else None

    from workflow import integrity

    dh = integrity.is_day_halted()
    out["day_halt"] = f"当日停手已触发：{dh}" if dh else None

    from workflow import sources

    st = {s["name"]: s for s in sources.status()}
    if st["sina"]["state"] == "cooldown" and st["eastmoney"]["state"] == "cooldown":
        out["sources"] = "主备行情源均冷却中，当前靠本地库/缓存兜底：" + st["sina"]["last_err"]
    else:
        out["sources"] = None

    out["data_stale"] = None
    if _in_day_session(now.time()):
        log = STATE_DIR / "data_sync.log"
        try:
            age = (now.timestamp() - log.stat().st_mtime) / 60
        except OSError:
            age = 999
        if age > 20:
            out["data_stale"] = f"行情数据断流：data_sync.log 已 {age:.0f} 分钟未更新"

    broker = make_broker()
    prices = md.live_prices([v.code for v in UNIVERSE])
    equity = broker.equity(prices)
    out["floor"] = f"权益触及保本线：{equity:.0f} ≤ {floor_equity():.0f}，已触发清仓停手" if equity <= floor_equity() else None
    base = _read(BASELINE)
    if base.get("equity") and (now.timestamp() - base.get("ts", 0)) < 6 * 3600:
        drop = (base["equity"] - equity) / base["equity"]
        out["equity_drop"] = f"权益骤降 {drop:.1%}：{base['equity']:.0f} → {equity:.0f} 元（1 分钟内）" if drop >= DROP_PCT else None
    _write(BASELINE, {"equity": equity, "ts": now.timestamp()})
    return out


def heal_missing(results: dict, now: datetime) -> list[str]:
    """进程缺失→立即自动拉起；返回本轮自愈成功的标签。反复缺失停止重试升级人工。"""
    healed = []
    for key, msg in list(results.items()):
        if not msg or not key.startswith("proc:"):
            continue
        label = key[5:]
        att = _ATTEMPTS.setdefault(label, {"n": 0, "first": now.timestamp()})
        if now.timestamp() - att["first"] > 1800:
            att.update(n=0, first=now.timestamp())
        if att["n"] >= 3:
            results[key] = f"{label} 反复缺失（30分钟内自动拉起3次仍死），停止重试，需人工检查"
            continue
        att["n"] += 1
        try:
            _HEAL[key]()
        except Exception as exc:  # noqa: BLE001
            results[key] = f"{label} 缺失且自动拉起失败：{type(exc).__name__}: {exc}"
            continue
        time.sleep(3)
        kw, excl = _KW[label]
        if watchdog.running(kw, excl):
            results[key] = None
            healed.append(label)
        else:
            results[key] = f"{label} 缺失，自动拉起后仍未运行（第{att['n']}次）"
    return healed


_HEAL = {
    "proc:本地监控3000": lambda: watchdog.start(["-X", "utf8", "dashboard\\server.py"]),
    "proc:公网监控8443": lambda: watchdog.start(["-X", "utf8", "dashboard\\server.py", "--public", "--tls"]),
    "proc:数据同步": lambda: watchdog.start_logged(["-u", "-X", "utf8", "run_data_sync.py"], STATE_DIR / "data_sync.log"),
    "proc:QQ推送": lambda: watchdog.start_bat(ROOT / "QQ推送.bat"),
    "proc:交易时段守护": lambda: watchdog.start(["-X", "utf8", "run_session.py", "--night"]),
    "proc:风控守护": lambda: watchdog.start(["-X", "utf8", "run_guardian.py"]),
}
_KW = {
    "本地监控3000": ("dashboard\\server.py", "--public"),
    "公网监控8443": ("dashboard\\server.py --public", None),
    "数据同步": ("run_data_sync.py", None),
    "QQ推送": ("qq_bot_adapter.py", None),
    "交易时段守护": ("run_session.py", None),
    "风控守护": ("run_guardian.py", None),
}
_ATTEMPTS: dict = {}


def main() -> None:
    STATE_DIR.mkdir(parents=True, exist_ok=True)
    lock = FileLock(str(STATE_DIR / "health.lock"), timeout=0)
    try:
        lock.acquire()
    except Timeout:
        print("已有健康监控在运行，退出")
        return
    print("健康监控启动：每 60 秒自检，缺失自动拉起，异常推 QQ", flush=True)
    while True:
        now = datetime.now()
        try:
            results = checks(now)
            healed = heal_missing(results, now)
        except Exception as exc:  # noqa: BLE001
            print(f"自检失败：{exc}", flush=True)
            time.sleep(60)
            continue
        alerts = _read(ALERTS)
        active = set(alerts.get("active", []))
        last = alerts.get("last", {})
        last_heal = alerts.get("last_heal", {})
        for label in healed:
            if now.timestamp() - last_heal.get(label, 0) >= COOLDOWN:
                notify.emit("alert", f"【期货模拟盘·自愈】{now:%m-%d %H:%M}\n{label} 进程缺失，已自动拉起，无需人工")
                last_heal[label] = now.timestamp()
                print(f"[自愈] {label}", flush=True)
        for key, message in results.items():
            if message:
                if key not in active and (now.timestamp() - last.get(key, 0)) >= COOLDOWN:
                    notify.emit("alert", f"【期货模拟盘·健康告警】{now:%m-%d %H:%M}\n{message}")
                    last[key] = now.timestamp()
                    active.add(key)
                    print(f"[告警] {key}: {message}", flush=True)
            elif key in active:
                notify.emit("alert", f"【期货模拟盘·恢复】{now:%m-%d %H:%M}\n{key} 已恢复正常")
                active.discard(key)
                print(f"[恢复] {key}", flush=True)
        _write(ALERTS, {"active": sorted(active), "last": last, "last_heal": last_heal})
        time.sleep(60)


if __name__ == "__main__":
    main()
