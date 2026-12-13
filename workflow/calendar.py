"""交易日历：用 A 股交易日判断是否开市，缓存到本地，避免节假日空跑。"""
from __future__ import annotations

import json
from datetime import date, datetime, timedelta

from .settings import STATE_DIR

CACHE = STATE_DIR / "trade_dates.json"


def _load() -> dict:
    try:
        return json.loads(CACHE.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return {}


def trade_dates() -> set[str]:
    data = _load()
    updated = data.get("updated", "")
    if updated and (datetime.now() - datetime.fromisoformat(updated)) < timedelta(days=7) and data.get("dates"):
        return set(data["dates"])
    try:
        import akshare as ak

        df = ak.calendar_trade_date_hist_sina()
        dates = sorted({d.strftime("%Y-%m-%d") if hasattr(d, "strftime") else str(d)[:10] for d in df["trade_date"]})
        STATE_DIR.mkdir(parents=True, exist_ok=True)
        CACHE.write_text(json.dumps({"updated": datetime.now().isoformat(timespec="seconds"), "dates": dates}), encoding="utf-8")
        return set(dates)
    except Exception:  # noqa: BLE001
        return set(data.get("dates") or [])


def is_trading_day(day: date | None = None) -> bool:
    day = day or date.today()
    dates = trade_dates()
    if dates:
        return day.strftime("%Y-%m-%d") in dates
    return day.weekday() < 5