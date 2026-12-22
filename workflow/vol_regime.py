"""高波动状态过滤（人工批准2026-12-22 抬夏普）：截面平均 ATR% 高于近 60 日 80 分位时暂停新开仓。

离线证据(2012-2026 组合回测 study_sharpe V4)：两段样本夏普 0.58/0.91 vs 无过滤 0.53/0.58。
只读 D1 复权数据；按日缓存，不写交易状态。
"""
from __future__ import annotations

from datetime import datetime

import numpy as np

from . import store
from .settings import VOL_REGIME_FILTER_ENABLED, VOL_REGIME_PCT, VOL_REGIME_WINDOW

_CACHE: dict = {}


def _atr_pct_series(code: str, n: int = 14) -> dict:
    df = store.load_candles(code, "D1")
    if df is None or df.empty:
        return {}
    h = df["high"].to_numpy(float)
    l = df["low"].to_numpy(float)
    c = df["close"].to_numpy(float)
    tr = np.maximum(h[1:] - l[1:], np.maximum(np.abs(h[1:] - c[:-1]), np.abs(l[1:] - c[:-1])))
    atr = np.zeros(len(c))
    run = 0.0
    for i in range(len(c)):
        if i >= 1:
            run += tr[i - 1]
            if i >= n:
                run -= tr[i - n]
            atr[i] = run / min(i, n)
    out = {}
    for i in range(n, len(c)):
        if c[i] > 0 and atr[i] > 0:
            out[int(df["time"].iloc[i])] = atr[i] / c[i]
    return out


def market_vol_snapshot(codes: list[str]) -> tuple[float, float, int]:
    """返回 (当前截面平均ATR%, 近window日该指标的VOL_REGIME_PCT分位阈值, 可用天数)。"""
    per = {c: _atr_pct_series(c) for c in codes}
    all_ts = sorted({t for m in per.values() for t in m})
    vals = []
    for t in all_ts[-VOL_REGIME_WINDOW - 1:]:
        xs = [m[t] for m in per.values() if t in m]
        if len(xs) >= max(3, len(codes) // 2):
            vals.append(float(np.mean(xs)))
    if len(vals) < 10:
        return 0.0, 1.0, len(vals)
    cur = vals[-1]
    hist = vals[:-1][-VOL_REGIME_WINDOW:]
    return cur, float(np.percentile(hist, VOL_REGIME_PCT)), len(vals)


def market_vol_ok(codes: list[str], today: str | None = None) -> bool:
    """True=允许新开仓；高波动状态返回False。开关关闭恒True。"""
    if not VOL_REGIME_FILTER_ENABLED:
        return True
    key = today or datetime.now().strftime("%Y-%m-%d")
    if key not in _CACHE:
        cur, thr, n = market_vol_snapshot(codes)
        _CACHE.clear()
        _CACHE[key] = (cur <= thr, cur, thr, n)
    return _CACHE[key][0]