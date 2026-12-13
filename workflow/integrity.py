"""数据完整性校验：K线缺根/断流时闸门本轮不开新仓，连续失败升级为当日停手。

免费接口（新浪/akshare）早盘易抖动丢包；若 PA 拿到缺根或过期的K线会变成"瞎子"。
这里在 execute 前校验：盘中最后一根K线时延、序列缺根、日线新鲜度。
单轮失败→本轮 halt；连续 3 轮失败→写当日停手标记（今天不再开新仓），并推 QQ 告警。
不采用"延迟10秒就全天停"——15分钟K线+10分钟LLM节奏下那会误杀绝大多数交易日。
"""
from __future__ import annotations

import json
from datetime import datetime, time as clock

from . import store
from .settings import INTRADAY_PERIOD, STATE_DIR

DAY_SESSIONS = ((clock(9, 0), clock(11, 30)), (clock(13, 30), clock(15, 0)))
# 时延阈值随K线周期缩放：15分钟→25min，10分钟→17min（而非固定3分钟误杀）
MAX_BAR_AGE_MIN = int(INTRADAY_PERIOD) * 1.6 + 1
CONSEC_DAY_HALT = 3
STATE = STATE_DIR / "integrity.json"


def _read() -> dict:
    try:
        return json.loads(STATE.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return {"consec": 0, "day": "", "issues": []}


def _write(d: dict) -> None:
    STATE_DIR.mkdir(parents=True, exist_ok=True)
    STATE.write_text(json.dumps(d, ensure_ascii=False), encoding="utf-8")


def day_halt_path(day: str):
    return STATE_DIR / f"trade_halt_{day}.json"


def is_day_halted(now: datetime | None = None) -> str | None:
    now = now or datetime.now()
    p = day_halt_path(now.strftime("%Y%m%d"))
    try:
        return json.loads(p.read_text(encoding="utf-8")).get("reason", "当日停手")
    except (OSError, json.JSONDecodeError):
        return None


def _in_session(t: clock) -> bool:
    return any(s <= t < e for s, e in DAY_SESSIONS)


def check_intraday(code: str, now: datetime) -> list[str]:
    issues = []
    df = store.load_candles(code, "15")
    if df is None or df.empty:
        return [f"{code}: 无15分钟K线"]
    ts = df["time"].tolist()
    last = datetime.fromtimestamp(ts[-1])
    age = (now - last).total_seconds() / 60
    if _in_session(now.time()):
        if age > MAX_BAR_AGE_MIN:
            issues.append(f"{code}: 最后一根15分K线已 {age:.0f} 分钟未更新")
        # 序列缺根：相邻间隔显著大于15分钟（排除午休/开盘边界）
        for a, b in zip(ts[-12:], ts[-11:]):
            gap = (b - a) / 60
            da, db = datetime.fromtimestamp(a), datetime.fromtimestamp(b)
            same_session = _in_session(da.time()) and _in_session(db.time())
            if same_session and gap > 20:
                issues.append(f"{code}: K线缺根 {da:%H:%M}→{db:%H:%M}")
                break
    return issues


def gate(now: datetime | None = None) -> tuple[bool, list[str]]:
    """返回 (是否放行, 问题列表)。失败累加 consec，达阈值写当日停手。"""
    now = now or datetime.now()
    day = now.strftime("%Y%m%d")
    st = _read()
    if st.get("day") != day:
        st = {"consec": 0, "day": day, "issues": []}
    if is_day_halted(now):
        return False, [is_day_halted(now)]
    if not _in_session(now.time()):
        return True, []
    from . import market_data as md
    from .settings import UNIVERSE

    issues = []
    qa = md.quote_age_seconds()
    if qa is not None and qa > 90:
        issues.append(f"实时报价断流 {qa:.0f}s（>90s），降级缓存不可用于开仓")
    for v in UNIVERSE:
        issues += check_intraday(v.code, now)
        for tf in ("15", "D1"):
            srcs = store.series_sources(v.code, tf)
            if len(srcs) > 1:
                issues.append(f"{v.code} {tf}: 异源混拼 {srcs}，形态不可信")
    if issues:
        st["consec"] = int(st.get("consec", 0)) + 1
        st["issues"] = issues[:10]
        if st["consec"] >= CONSEC_DAY_HALT:
            reason = f"数据完整性连续 {st['consec']} 轮失败，当日停手：{'；'.join(issues[:3])}"
            day_halt_path(day).write_text(json.dumps({"reason": reason, "ts": now.isoformat(timespec="seconds")}, ensure_ascii=False), encoding="utf-8")
        _write(st)
        return False, issues
    st["consec"] = 0
    st["issues"] = []
    _write(st)
    return True, []