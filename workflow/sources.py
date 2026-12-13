"""多源行情故障切换：新浪(主) → 东财(备) → 本地中央库/缓存(兜底)。

每个源记录健康度与冷却：失败/限流后进入冷却，期间跳过该源避免反复捶打；
冷却期满自动重试。返回 (数据, 实际服务源名) 供黑匣子/周报/监控展示。
已实测不可用的源（腾讯国内主连、新浪inner JSONP、交易所K线）不纳入，避免死适配器。
"""
from __future__ import annotations

import json
import time
from datetime import datetime

import pandas as pd

from . import market_data as md, store
from .settings import STATE_DIR

HEALTH = STATE_DIR / "sources.json"

EM_MAIN = {
    "c": "玉米主连", "cs": "淀粉主连", "m": "豆粕主连", "rm": "菜粕主连",
    "ma": "甲醇主连", "ta": "PTA主连", "fg": "玻璃主连", "sa": "纯碱主连",
    "ur": "尿素主连", "v": "PVC主连", "rb": "螺纹钢主连", "sr": "白糖主连",
}


def _read() -> dict:
    try:
        return json.loads(HEALTH.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return {}


def _write(d: dict) -> None:
    STATE_DIR.mkdir(parents=True, exist_ok=True)
    HEALTH.write_text(json.dumps(d, ensure_ascii=False), encoding="utf-8")


def mark(name: str, ok: bool, err: str = "") -> None:
    d = _read()
    rec = d.setdefault(name, {"ok": 0, "fail": 0, "cooldown_until": 0, "last_err": "", "served": 0})
    if ok:
        rec["ok"] += 1
        rec["served"] += 1
        rec["cooldown_until"] = 0
        rec["last_ok"] = datetime.now().isoformat(timespec="seconds")
    else:
        rec["fail"] += 1
        rec["last_err"] = err[:160]
        rec["last_fail"] = datetime.now().isoformat(timespec="seconds")
        rec["cooldown_until"] = time.time() + (300 if "限流" in err or "RateLimit" in err else 60)
    _write(d)


def available(name: str) -> bool:
    return time.time() >= _read().get(name, {}).get("cooldown_until", 0)


def status() -> list[dict]:
    d = _read()
    out = []
    for name in ("sina", "eastmoney", "local_db", "cache"):
        rec = d.get(name, {})
        out.append({
            "name": name,
            "state": "cooldown" if time.time() < rec.get("cooldown_until", 0) else "ready",
            "ok": rec.get("ok", 0), "fail": rec.get("fail", 0), "served": rec.get("served", 0),
            "last_err": rec.get("last_err", ""),
        })
    return out


def _em_daily(variety) -> pd.DataFrame:
    import akshare as ak

    raw = ak.futures_hist_em(symbol=EM_MAIN[variety.code], period="daily",
                             start_date="20100101", end_date=datetime.now().strftime("%Y%m%d"))
    df = raw.rename(columns={"日期": "date", "开盘": "open", "收盘": "close", "最高": "high", "最低": "low", "成交量": "tick_volume"})
    df = df[["date", "open", "high", "low", "close", "tick_volume"]].copy()
    local = pd.to_datetime(df["date"]).dt.tz_localize("Asia/Shanghai")
    df["time"] = local.map(lambda ts: int(ts.timestamp())).astype("int64")
    return df.drop(columns=["date"]).reset_index(drop=True)[["time", "open", "high", "low", "close", "tick_volume"]]


def fetch_daily_chain(variety) -> tuple[pd.DataFrame, str]:
    """交易用日线只走同源链：新浪 → 本地库(新浪累积)。东财不做混拼兜底，仅交叉校验。"""
    if available("sina"):
        try:
            df = md.fetch_daily(variety.sina)
            if len(df):
                mark("sina", True)
                return df, "sina"
        except Exception as exc:  # noqa: BLE001
            mark("sina", False, f"{type(exc).__name__}: {exc}")
    df = store.load_candles(variety.code, "D1")
    if df is not None and len(df):
        mark("local_db", True)
        return df, "local_db"
    raise RuntimeError(f"{variety.code}: 全部日线源不可用")


_HEARTBEAT_CONSEC = 0


def heartbeat(timeout: float = 1.5) -> bool:
    """采集层心跳：连续3次短超时即把新浪标记 DOWN（冷却），后续请求直接走兜底不再等超时。"""
    global _HEARTBEAT_CONSEC
    import requests

    try:
        r = requests.get("https://hq.sinajs.cn/list=nf_FG0", headers={"Referer": "https://finance.sina.com.cn"}, timeout=timeout)
        ok = r.status_code == 200 and "nf_" in r.text
    except Exception:  # noqa: BLE001
        ok = False
    if ok:
        _HEARTBEAT_CONSEC = 0
        d = _read()
        if d.get("sina", {}).get("cooldown_until"):
            d["sina"]["cooldown_until"] = 0
            _write(d)
        return True
    _HEARTBEAT_CONSEC += 1
    if _HEARTBEAT_CONSEC >= 3:
        mark("sina", False, f"心跳连续{_HEARTBEAT_CONSEC}次超时→DOWN")
        _HEARTBEAT_CONSEC = 0
    return False


def crosscheck_daily(variety) -> float | None:
    """东财 vs 本地(新浪) 最后一根日线收盘偏差%；仅校验告警，不喂给形态决策。"""
    if not available("eastmoney"):
        return None
    try:
        em = _em_daily(variety)
        local = store.load_candles(variety.code, "D1")
        if em is None or local is None or not len(em) or not len(local):
            return None
        a, b = float(em["close"].iloc[-1]), float(local["close"].iloc[-1])
        mark("eastmoney", True)
        return round(abs(a - b) / b * 100, 3) if b else None
    except Exception as exc:  # noqa: BLE001
        mark("eastmoney", False, f"{type(exc).__name__}: {exc}")
        return None


def fetch_intraday_chain(variety, period: str = "15") -> tuple[pd.DataFrame, str]:
    if available("sina"):
        try:
            df = md.intraday_bars(variety.sina, period)
            if len(df):
                mark("sina", True)
                return df, "sina"
        except Exception as exc:  # noqa: BLE001
            mark("sina", False, f"{type(exc).__name__}: {exc}")
    df = store.load_candles(variety.code, period)
    if df is not None and len(df):
        mark("local_db", True)
        return df, "local_db"
    raise RuntimeError(f"{variety.code}: 全部分钟源不可用")


def fetch_quotes_chain(codes) -> tuple[dict, str]:
    prices = md.live_prices(codes)
    if prices:
        mark("sina", True)
        return prices, "sina"
    mark("sina", False, "实时报价空/失败")
    cached = md.last_good_quotes(codes)
    if cached:
        mark("cache", True)
        return cached, "cache"
    return {}, "none"