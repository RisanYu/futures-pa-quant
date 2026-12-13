"""健康监控：进程存活 / 权益骤降 / 熔断 / 数据断流 → QQ 推送告警。

对应参考架构里「容器挂了 / 余额骤降直接发手机」的监控脚本。
每 60 秒自检一轮；同一告警 30 分钟内不重复发，恢复时发一条恢复通知。
由看门狗拉起常驻。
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
from workflow.settings import GUARDIAN_POLL_SECONDS, STATE_DIR, UNIVERSE

BASELINE = STATE_DIR / "health_baseline.json"
ALERTS = STATE_DIR / "health_alerts.json"
COOLDOWN = 1800
DROP_PCT = 0.05


def _read(path) -> dict:
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return {}


def _write(path, data) -> None:
    path.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")


def in_hours(now: datetime) -> bool:
    return is_trading_day(now.date()) and clock(8, 45) <= now.time() <= clock(15, 5)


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

    if hours:
        log = STATE_DIR / "data_sync.log"
        try:
            age = (now.timestamp() - log.stat().st_mtime) / 60
        except OSError:
            age = 999
        out["data_stale"] = f"行情数据断流：data_sync.log 已 {age:.0f} 分钟未更新" if age > 15 else None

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


def main() -> None:
    STATE_DIR.mkdir(parents=True, exist_ok=True)
    lock = FileLock(str(STATE_DIR / "health.lock"), timeout=0)
    try:
        lock.acquire()
    except Timeout:
        print("已有健康监控在运行，退出")
        return
    print("健康监控启动：每 60 秒自检，异常推 QQ", flush=True)
    while True:
        now = datetime.now()
        try:
            results = checks(now)
        except Exception as exc:  # noqa: BLE001
            print(f"自检失败：{exc}", flush=True)
            time.sleep(60)
            continue
        alerts = _read(ALERTS)
        active = set(alerts.get("active", []))
        last = alerts.get("last", {})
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
        _write(ALERTS, {"active": sorted(active), "last": last})
        time.sleep(60)


if __name__ == "__main__":
    main()