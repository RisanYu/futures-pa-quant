from __future__ import annotations

import time
from datetime import datetime, time as clock, timedelta

import pandas as pd

from .settings import TIMEFRAME, Variety


def parquet_path(data_dir, variety: Variety):
    return data_dir / f"{variety.code}_{TIMEFRAME}.parquet"


def fetch_daily(sina: str) -> pd.DataFrame:
    """主力连续日线，只保留已走完的 K 线。"""
    import akshare as ak

    raw = ak.futures_zh_daily_sina(symbol=sina)
    df = raw.rename(columns={"date": "date", "volume": "tick_volume"})
    df = df[["date", "open", "high", "low", "close", "tick_volume"]].copy()
    dates = pd.to_datetime(df["date"])
    cutoff = pd.Timestamp.now().normalize() + pd.Timedelta(hours=15)
    df = df[dates + pd.Timedelta(hours=15) <= cutoff]
    df = df[df["tick_volume"] > 0]
    local = dates[df.index].dt.tz_localize("Asia/Shanghai")
    df["time"] = local.map(lambda ts: int(ts.timestamp())).astype("int64")
    return df.drop(columns=["date"]).reset_index(drop=True)[
        ["time", "open", "high", "low", "close", "tick_volume"]
    ]


def _expected_daily_date() -> str:
    """最近一根应已走完的日线日期：今天 15:05 前是上一交易日，之后是今天。"""
    from .calendar import trade_dates

    now = datetime.now()
    today = now.strftime("%Y-%m-%d")
    completed = [d for d in sorted(trade_dates()) if d < today or (d == today and now.time() >= clock(15, 5))]
    return completed[-1] if completed else ""


def update_all(data_dir, universe) -> dict[str, pd.DataFrame]:
    """库优先：中央库够新就直接用，否则联网拉取并回写库；parquet 始终同步供下游读取。"""
    import akshare as ak

    from . import store

    store.init_db()
    expected = _expected_daily_date()
    data_dir.mkdir(parents=True, exist_ok=True)
    frames: dict[str, pd.DataFrame] = {}
    main_loaded = False
    for variety in universe:
        df = store.load_candles(variety.code, TIMEFRAME)
        fresh = False
        if df is not None and len(df) and expected:
            last_date = datetime.fromtimestamp(int(df["time"].iloc[-1])).strftime("%Y-%m-%d")
            fresh = last_date >= expected
        if not fresh:
            if not main_loaded:
                ak.futures_display_main_sina()
                main_loaded = True
            from . import sources

            df, _src = sources.fetch_daily_chain(variety)
            store.upsert_candles(variety.code, TIMEFRAME, df, src=_src)
        if df is None or not len(df):
            # 单品种无数据不能崩整轮：跳过交给完整性闸门判定，其余品种继续
            print(f"[WARN] {variety.name} 日线为空，本轮跳过该品种", flush=True)
            continue
        df.to_parquet(parquet_path(data_dir, variety), index=False)
        frames[variety.code] = df
    return frames


def closed_intraday(variety, period: str = "15", now=None) -> pd.DataFrame:
    """只返回已收盘确认的K线（硬条件）：盘中未走完的bar只供展示，不进分析/候选。"""
    from . import contracts

    now = now or datetime.now()
    df = cached_intraday(variety, period)
    tf = int(period)
    mask = [contracts.is_bar_closed(variety.code, int(t), tf, now) for t in df["time"]]
    return df[mask].reset_index(drop=True)


def cached_intraday(variety, period: str = "15") -> pd.DataFrame:
    """盘中K线库优先：最后一根在 25 分钟内（或已收盘且是今天的）直接用库，否则联网并入库。"""
    from . import store

    df = store.load_candles(variety.code, period)
    now = datetime.now()
    if df is not None and len(df):
        last = datetime.fromtimestamp(int(df["time"].iloc[-1]))
        age_min = (now - last).total_seconds() / 60
        outside_session = now.time() >= clock(15, 0) or now.time() < clock(9, 0)
        if last.date() == now.date() and (age_min <= 25 or outside_session):
            return df
    from . import sources

    fetched, _src = sources.fetch_intraday_chain(variety, period)
    store.upsert_candles(variety.code, period, fetched, src=_src)
    return fetched


def recent_bars(df: pd.DataFrame, n: int = 10) -> list[dict]:
    tail = df.tail(n)
    return [
        {
            "date": datetime.fromtimestamp(int(row.time)).strftime("%Y-%m-%d"),
            "open": float(row.open),
            "high": float(row.high),
            "low": float(row.low),
            "close": float(row.close),
            "volume": float(row.tick_volume),
        }
        for row in tail.itertuples()
    ]


def change_pct(df: pd.DataFrame, days: int) -> float | None:
    if len(df) <= days:
        return None
    return round((df["close"].iloc[-1] / df["close"].iloc[-1 - days] - 1) * 100, 2)


def next_day(date_str: str) -> str | None:
    """给定 K 线日期之后的一个自然日，用于把新增 K 线计入模拟盘。"""
    return (datetime.strptime(date_str, "%Y-%m-%d") + timedelta(days=1)).strftime("%Y-%m-%d")


def live_prices(codes) -> dict[str, float]:
    """实时行情：一次请求取回多个主力连续合约的最新价，失败时返回空。"""
    import re

    import requests

    from .settings import UNIVERSE

    sina_of = {v.code: v.sina for v in UNIVERSE}
    code_of = {v.sina: v.code for v in UNIVERSE}
    try:
        url = "https://hq.sinajs.cn/list=" + ",".join("nf_" + sina_of[code] for code in codes)
        t0 = time.time()
        response = requests.get(url, headers={"Referer": "https://www.finance.sina.com.cn"}, timeout=6)
        global _QUOTE_LATENCY_MS
        _QUOTE_LATENCY_MS = (time.time() - t0) * 1000
        response.encoding = "gbk"
        prices: dict[str, float] = {}
        for sina, raw in re.findall(r'var hq_str_nf_(\w+)="([^"]*)"', response.text):
            fields = raw.split(",")
            price = float(fields[6]) if len(fields) > 6 else 0.0
            if price > 0 and sina in code_of:
                prices[code_of[sina]] = price
        if prices:
            global _QUOTE_TS
            _QUOTE_TS = time.time()
            _LAST_GOOD.update(prices)
        return prices
    except Exception:  # noqa: BLE001
        return {}


_QUOTE_TS = 0.0
_QUOTE_LATENCY_MS = 0.0
_LAST_GOOD: dict = {}


def last_good_quotes(codes) -> dict:
    """最近一次成功报价的缓存，主源断流时兜底（配合时延闸门限制使用）。"""
    return {c: _LAST_GOOD[c] for c in codes if c in _LAST_GOOD}


def quote_age_seconds() -> float | None:
    """距上一次成功取到实时报价的秒数；从未成功过返回 None。"""
    return (time.time() - _QUOTE_TS) if _QUOTE_TS else None


def quote_latency_ms() -> float:
    """上一次实时报价请求的耗时毫秒（接口延迟黑匣子指标）。"""
    return _QUOTE_LATENCY_MS


def intraday_bars(sina: str, period: str = "15") -> pd.DataFrame:
    """分钟线，列与日线一致，供盘中分析使用。"""
    import akshare as ak

    raw = ak.futures_zh_min_sina(symbol=sina, period=period)
    df = raw.rename(columns={"volume": "tick_volume"})[["datetime", "open", "high", "low", "close", "tick_volume"]].copy()
    local = pd.to_datetime(df["datetime"]).dt.tz_localize("Asia/Shanghai")
    df["time"] = local.map(lambda ts: int(ts.timestamp())).astype("int64")
    return df.drop(columns=["datetime"]).reset_index(drop=True)[["time", "open", "high", "low", "close", "tick_volume"]]


def pa_bars(df: pd.DataFrame, n: int):
    """PA_Agent 需要的 K 线格式：从新到旧，时间戳为毫秒。"""
    import sys

    from .settings import PA_REPO

    if str(PA_REPO) not in sys.path:
        sys.path.insert(0, str(PA_REPO))
    from pa_agent.data.base import KlineBar

    tail = df.tail(n).iloc[::-1]
    prev_close = df["close"].shift(1).iloc[-n:]
    bars = []
    for i, row in enumerate(tail.itertuples()):
        pct = None if pd.isna(prev_close.iloc[i]) or not prev_close.iloc[i] else (row.close / prev_close.iloc[i] - 1) * 100
        bars.append(
            KlineBar(
                seq=i + 1,
                ts_open=int(row.time) * 1000,
                open=float(row.open),
                high=float(row.high),
                low=float(row.low),
                close=float(row.close),
                volume=float(row.tick_volume),
                pct_chg=pct,
                closed=True,
            )
        )
    return bars
