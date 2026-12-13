"""数据完整性校验：K线缺根/断流时闸门本轮不开新仓，连续失败升级为当日停手。

免费接口（新浪/akshare）早盘易抖动丢包；若 PA 拿到缺根或过期的K线会变成"瞎子"。
这里在 execute 前校验：盘中最后一根K线时延、序列缺根、日线新鲜度。
单轮失败→本轮 halt；连续 3 轮失败→写当日停手标记（今天不再开新仓），并推 QQ 告警。
不采用"延迟10秒就全天停"——15分钟K线+10分钟LLM节奏下那会误杀绝大多数交易日。
"""
from __future__ import annotations

import json
from datetime import datetime, time as clock, timedelta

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


LEVEL_OK = "ok"
LEVEL_CONTINUE = "degraded_continue"   # 缺历史K等可回补问题：补后继续
LEVEL_STOP = "must_stop"               # 混拼/时间戳倒退/重复K/换月/封板/断流：禁止新开仓


def series_quality(code: str, tf: str, now: datetime) -> tuple[list[str], list[str], bool]:
    """返回 (必须停问题, 可继续问题, 是否存在近端缺根)。"""
    from . import contracts, store

    stop: list[str] = []
    cont: list[str] = []
    df = store.load_candles(code, tf)
    if df is None or df.empty:
        return [f"{code} {tf}: 无K线"], [], False
    ts = df["time"].tolist()
    if len(ts) != len(set(ts)):
        stop.append(f"{code} {tf}: 重复K线")
    if any(b <= a for a, b in zip(ts, ts[1:])):
        stop.append(f"{code} {tf}: 时间戳倒退")
    # 入库时拦截到的倒退/重复（存储层PK+排序会掩盖，故读入库异常记录）
    try:
        import json as _json

        hist = _json.loads((STATE_DIR / "ingest_anomalies.json").read_text(encoding="utf-8"))
        recent = [h for h in hist if h["code"] == code and h["tf"] == tf and (datetime.now() - datetime.fromisoformat(h["ts"])).total_seconds() < 86400]
        if recent:
            stop.append(f"{code} {tf}: 入库时间戳倒退/重复 {len(recent)} 次")
    except (OSError, ValueError):
        pass
    if len(store.series_sources(code, tf)) > 1:
        stop.append(f"{code} {tf}: 异源/换月混拼")
    tail = df.tail(13)
    gap = False
    tlist = tail["time"].tolist()
    for a, b in zip(tlist, tlist[1:]):
        da, db = datetime.fromtimestamp(a), datetime.fromtimestamp(b)
        if tf.isdigit():
            missing = (b - a) / 60 > int(tf) * 1.4 and contracts.in_session(code, da) and contracts.in_session(code, db)
        else:
            from .calendar import trade_dates

            dates = trade_dates()
            missing = any(dates and (da + timedelta(days=i)).strftime("%Y-%m-%d") in dates for i in range(1, (db.date() - da.date()).days))
        if missing:
            gap = True
            cont.append(f"{code} {tf}: 缺根 {da:%m-%d %H:%M}→{db:%m-%d %H:%M}（回补后继续）")
            break
    if tf.isdigit() and contracts.in_session(code, now):
        last = datetime.fromtimestamp(ts[-1])
        age = (now - last).total_seconds() / 60
        if age > int(tf) * 1.6 + 1:
            gap = True
            cont.append(f"{code} {tf}: 最新K线过期 {age:.0f}min（回补后继续）")
    if len(df) >= 2:
        pc, po = float(df["close"].iloc[-2]), float(df["open"].iloc[-1])
        if contracts.detect_rollover(code, pc, po):
            stop.append(f"{code} {tf}: 疑似换月跳空")
        hi, lo = float(df["high"].iloc[-1]), float(df["low"].iloc[-1])
        if contracts.detect_limit(code, pc, hi, lo):
            stop.append(f"{code} {tf}: 封板（禁止新开仓）")
    return stop, cont, gap


def gate(now: datetime | None = None) -> tuple[str, list[str]]:
    """分级闸门：ok / degraded_continue(回补后继续) / must_stop(禁止新开仓)。"""
    now = now or datetime.now()
    day = now.strftime("%Y%m%d")
    st = _read()
    if st.get("day") != day:
        st = {"consec": 0, "day": day, "issues": []}
    halted = is_day_halted(now)
    if halted:
        return LEVEL_STOP, [halted]
    from . import contracts, market_data as md, sources, store
    from .settings import UNIVERSE

    if not any(contracts.in_session(v.code, now) for v in UNIVERSE):
        return LEVEL_OK, []
    stop: list[str] = []
    cont: list[str] = []
    qa = md.quote_age_seconds()
    if qa is not None and qa > 90:
        stop.append(f"实时报价断流 {qa:.0f}s（>90s）")
    for v in UNIVERSE:
        for tf in ("15", "D1"):
            s, c, gap = series_quality(v.code, tf, now)
            stop += s
            if gap and tf == "15":
                try:
                    df, src = sources.fetch_intraday_chain(v, tf)
                    store.upsert_candles(v.code, tf, df, src=src)
                    s2, c2, gap2 = series_quality(v.code, tf, now)
                    if not gap2:
                        cont += [x for x in c if "缺根" in x or "过期" in x]
                        stop += s2
                        continue
                except Exception:  # noqa: BLE001
                    pass
                stop += [x for x in c if "缺根" in x or "过期" in x]  # 补不上→必须停
            else:
                cont += c
    if stop:
        st["consec"] = int(st.get("consec", 0)) + 1
        st["issues"] = stop[:10]
        if st["consec"] >= CONSEC_DAY_HALT:
            reason = f"数据完整性连续 {st['consec']} 轮必须停：{'；'.join(stop[:3])}"
            day_halt_path(day).write_text(json.dumps({"reason": reason, "ts": now.isoformat(timespec="seconds")}, ensure_ascii=False), encoding="utf-8")
        _write(st)
        return LEVEL_STOP, stop
    st["consec"] = 0
    st["issues"] = cont[:10]
    _write(st)
    return (LEVEL_CONTINUE if cont else LEVEL_OK), cont