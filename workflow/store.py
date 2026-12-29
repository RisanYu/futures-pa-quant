"""中央数据库：K线、决策、成交、AI练习记录，单文件 SQLite（WAL，多进程安全）。

对应参考架构里的 PostgreSQL + auto_trader.db：采集进程写 K 线，工作流写决策与成交，
复盘页和热力图从这里读。零安装，不引外部服务。
"""
from __future__ import annotations

import json
import sqlite3
from contextlib import contextmanager
from datetime import datetime

import pandas as pd

from .settings import STATE_DIR, UNIVERSE

DB_PATH = STATE_DIR / "quant.db"
NAMES = {v.code: v.name for v in UNIVERSE}

_SCHEMA = """
CREATE TABLE IF NOT EXISTS candles(
    code TEXT NOT NULL, tf TEXT NOT NULL, ts INTEGER NOT NULL,
    open REAL, high REAL, low REAL, close REAL, volume REAL,
    PRIMARY KEY(code, tf, ts)
);
CREATE TABLE IF NOT EXISTS decisions(
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    ts TEXT NOT NULL, cycle TEXT NOT NULL, mode TEXT,
    code TEXT NOT NULL, name TEXT,
    pa_direction TEXT, pa_order_type TEXT, pa_confidence REAL,
    pa_entry REAL, pa_stop REAL, pa_target REAL, pa_reason TEXT,
    candidate INTEGER DEFAULT 0,
    rollout_json TEXT, factor_json TEXT, daily_json TEXT,
    manager_lots INTEGER, manager_reason TEXT, pending_json TEXT
);
CREATE TABLE IF NOT EXISTS fills(
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    time TEXT NOT NULL, code TEXT NOT NULL, action TEXT, volume INTEGER,
    price REAL, pnl REAL, fee REAL, slippage REAL, reason TEXT, equity_after REAL,
    source TEXT DEFAULT 'workflow',
    UNIQUE(time, code, action, volume, price, reason)
);
CREATE TABLE IF NOT EXISTS practice(
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    ts TEXT NOT NULL, code TEXT NOT NULL, name TEXT, tf TEXT,
    scenario_ts INTEGER, ref_price REAL,
    direction TEXT, order_type TEXT, confidence REAL,
    entry REAL, stop REAL, target REAL, reason TEXT,
    exit_price REAL, exit_kind TEXT, pnl REAL, mfe REAL, mae REAL,
    bars_held INTEGER, tokens INTEGER
);
CREATE INDEX IF NOT EXISTS idx_decisions_cycle ON decisions(cycle);
CREATE INDEX IF NOT EXISTS idx_fills_time ON fills(time);
CREATE INDEX IF NOT EXISTS idx_practice_code ON practice(code, scenario_ts);
"""


@contextmanager
def db():
    STATE_DIR.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(DB_PATH, timeout=30)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA busy_timeout=30000")
    conn.execute("PRAGMA synchronous=NORMAL")
    cols = [r["name"] for r in conn.execute("PRAGMA table_info(candles)")]
    if not cols:
        # 全新空库：先建表，避免下面的 ALTER TABLE 打在空库上报 no such table
        conn.executescript(_SCHEMA)
        cols = [r["name"] for r in conn.execute("PRAGMA table_info(candles)")]
    if "src" not in cols:
        conn.execute("ALTER TABLE candles ADD COLUMN src TEXT DEFAULT 'sina'")
    pcols = [r["name"] for r in conn.execute("PRAGMA table_info(practice)")]
    if "kind" not in pcols:
        conn.execute("ALTER TABLE practice ADD COLUMN kind TEXT DEFAULT 'llm'")
    try:
        yield conn
        conn.commit()
    finally:
        conn.close()


def init_db() -> None:
    with db() as conn:
        conn.executescript(_SCHEMA)


def upsert_candles(code: str, tf: str, df: pd.DataFrame, src: str = "sina") -> int:
    """df 列：time/open/high/low/close/tick_volume，与 market_data 一致。src 标记来源防异源混拼。

    入库时拦截时间戳倒退/重复（新ts<=已有max ts），记入 ingest_anomalies 供闸门分级判必须停。
    """
    if df is None or df.empty:
        return 0
    with db() as conn:
        row = conn.execute("SELECT MAX(ts) AS m FROM candles WHERE code=? AND tf=?", (code, tf)).fetchone()
        max_ts = int(row["m"]) if row and row["m"] is not None else None
    anomalies = []
    if max_ts is not None and int(df["time"].max()) < max_ts:
        # 源头部回退（新交付的最大ts比已有还旧）才判倒退；回补历史旧bar属正常，不记异常
        anomalies = [max_ts]
    if anomalies:
        import json as _json
        from datetime import datetime as _dt

        p = STATE_DIR / "ingest_anomalies.json"
        try:
            hist = _json.loads(p.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            hist = []
        hist.append({"ts": _dt.now().isoformat(timespec="seconds"), "code": code, "tf": tf, "bad": anomalies[:5]})
        p.write_text(_json.dumps(hist[-50:], ensure_ascii=False), encoding="utf-8")
    rows = [
        (code, tf, int(r.time), float(r.open), float(r.high), float(r.low), float(r.close), float(r.tick_volume), src)
        for r in df.itertuples()
    ]
    with db() as conn:
        conn.executemany(
            """INSERT INTO candles(code, tf, ts, open, high, low, close, volume, src)
               VALUES(?,?,?,?,?,?,?,?,?)
               ON CONFLICT(code, tf, ts) DO UPDATE SET
                 open=excluded.open, high=excluded.high, low=excluded.low,
                 close=excluded.close, volume=excluded.volume, src=excluded.src""",
            rows,
        )
    return len(rows)


def load_candles(code: str, tf: str, limit: int | None = None) -> pd.DataFrame | None:
    sql = "SELECT ts, open, high, low, close, volume FROM candles WHERE code=? AND tf=? ORDER BY ts"
    with db() as conn:
        rows = conn.execute(sql, (code, tf)).fetchall()
    if not rows:
        return None
    df = pd.DataFrame([dict(r) for r in rows]).rename(columns={"ts": "time", "volume": "tick_volume"})
    return df.tail(limit).reset_index(drop=True) if limit else df


def series_sources(code: str, tf: str, tail: int = 60) -> list[str]:
    """最近 tail 根K线的来源集合；>1 表示异源混拼，形态不可信。"""
    with db() as conn:
        rows = conn.execute(
            "SELECT src FROM (SELECT src FROM candles WHERE code=? AND tf=? ORDER BY ts DESC LIMIT ?)",
            (code, tf, tail),
        ).fetchall()
    return sorted({r["src"] or "sina" for r in rows})


def latest_ts(code: str, tf: str) -> int | None:
    with db() as conn:
        row = conn.execute("SELECT MAX(ts) AS m FROM candles WHERE code=? AND tf=?", (code, tf)).fetchone()
    return int(row["m"]) if row and row["m"] is not None else None


def candle_counts() -> list[dict]:
    with db() as conn:
        rows = conn.execute(
            "SELECT code, tf, COUNT(*) AS n, MIN(ts) AS first, MAX(ts) AS last FROM candles GROUP BY code, tf ORDER BY code, tf"
        ).fetchall()
    return [dict(r) for r in rows]


def log_cycle(state: dict) -> int:
    """把一轮工作流的 PA 决策（含不下单）、候选路径规划、经理决定写入 decisions。"""
    decisions = state.get("pa_decisions") or {}
    if not decisions:
        return 0
    by_name = {}
    for item in (state.get("long_candidates") or []) + (state.get("short_candidates") or []):
        by_name[item["品种"]] = item
    plan = state.get("plan") or {}
    targets = {t["code"]: t for t in plan.get("targets") or []}
    pendings: dict[str, list] = {}
    for p in plan.get("pending") or []:
        pendings.setdefault(p["code"], []).append(p)
    cycle = datetime.now().isoformat(timespec="seconds")
    mode = state.get("pa_mode", "")

    def dump(value):
        return json.dumps(value, ensure_ascii=False) if value is not None else None

    rows = []
    for code, d in decisions.items():
        name = NAMES.get(code, code)
        cand = by_name.get(name) or {}
        t = targets.get(code)
        rows.append(
            (
                cycle, cycle, mode, code, name,
                d.get("direction"), d.get("order_type"), d.get("trade_confidence"),
                d.get("entry_price"), d.get("stop_loss"), d.get("take_profit"), d.get("reasoning"),
                1 if cand else 0,
                dump(cand.get("路径规划")), dump(cand.get("因子确认")), dump(cand.get("日线结构")),
                t["lots"] if t else None, t.get("reason") if t else None,
                dump(pendings.get(code)),
            )
        )
    with db() as conn:
        conn.executemany(
            """INSERT INTO decisions(ts, cycle, mode, code, name,
                 pa_direction, pa_order_type, pa_confidence, pa_entry, pa_stop, pa_target, pa_reason,
                 candidate, rollout_json, factor_json, daily_json, manager_lots, manager_reason, pending_json)
               VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
            rows,
        )
    return len(rows)


def sync_fills(fills: list[dict], source: str = "workflow") -> int:
    """成交流水入库，按唯一键幂等，可反复调用补齐历史。"""
    if not fills:
        return 0
    rows = [
        (
            f.get("time", ""), f.get("symbol", ""), f.get("action", ""), int(f.get("volume", 0)),
            float(f.get("price", 0)), float(f.get("pnl", 0)), float(f.get("fee", 0)),
            float(f.get("slippage_cost", 0)), f.get("reason", ""), float(f.get("equity_after", 0)), source,
        )
        for f in fills
    ]
    with db() as conn:
        before = conn.total_changes
        conn.executemany(
            """INSERT OR IGNORE INTO fills(time, code, action, volume, price, pnl, fee, slippage, reason, equity_after, source)
               VALUES(?,?,?,?,?,?,?,?,?,?,?)""",
            rows,
        )
        return conn.total_changes - before


def insert_practice(row: dict, kind: str = "llm") -> None:
    cols = (
        "ts", "code", "name", "tf", "scenario_ts", "ref_price", "direction", "order_type",
        "confidence", "entry", "stop", "target", "reason", "exit_price", "exit_kind",
        "pnl", "mfe", "mae", "bars_held", "tokens", "kind",
    )
    with db() as conn:
        conn.execute(
            f"INSERT INTO practice({','.join(cols)}) VALUES({','.join('?' for _ in cols)})",
            tuple(row.get(c) for c in cols[:-1]) + (kind,),
        )


def query(sql: str, params: tuple = ()) -> list[dict]:
    with db() as conn:
        return [dict(r) for r in conn.execute(sql, params).fetchall()]


def append_funnel(rec: dict) -> None:
    """前向漏斗台账（只追加，不改策略）：每层通过/否决都带唯一 reject_reason。"""
    import json as _json
    from .settings import STATE_DIR as _SD

    try:
        with open(_SD / "funnel_log.jsonl", "a", encoding="utf-8") as out:
            out.write(_json.dumps(rec, ensure_ascii=False) + "\n")
    except OSError:
        pass
