"""故障注入测试：断网 / 删K / 改时间戳 / 极端波动 / 换月 / 滑点 / 启动对账。

验证闸门分级、多源兜底、执行层保护、启动对账顺序是否按预期工作。
所有注入在临时代码/可恢复数据上进行，结束清理；不改动真实账户与参数。
运行：python tests/test_fault_injection.py
"""
from __future__ import annotations

import sys
import time
from datetime import datetime, timedelta
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import pandas as pd

from workflow import executor, integrity, market_data as md, sources, store
from workflow.settings import UNIVERSE

FAKE_NOW = datetime(2026, 12, 14, 10, 0)  # 周一盘中，用于闸门判定
RESULTS = []


def check(name, cond, detail=""):
    RESULTS.append((name, bool(cond), detail))
    print(f"[{'PASS' if cond else 'FAIL'}] {name} {detail}")


def clean_gate():
    integrity.day_halt_path(FAKE_NOW.strftime("%Y%m%d")).unlink(missing_ok=True)
    (store.STATE_DIR / "integrity.json").unlink(missing_ok=True)
    (store.STATE_DIR / "ingest_anomalies.json").unlink(missing_ok=True)


def case_network_cut():
    old_ts = md._QUOTE_TS
    md._QUOTE_TS = time.time() - 200  # 报价断流
    with mock.patch.object(md, "fetch_daily", side_effect=ConnectionError("模拟断网")), \
         mock.patch.object(md, "intraday_bars", side_effect=ConnectionError("模拟断网")), \
         mock.patch.object(md, "live_prices", return_value={}):
        df, src = sources.fetch_daily_chain(UNIVERSE[6])
        level, issues = integrity.gate(FAKE_NOW)
    check("断网→日线落本地同源兜底", src == "local_db", f"src={src}")
    check("断网+报价过期→must_stop", level == integrity.LEVEL_STOP, f"level={level}")
    md._QUOTE_TS = old_ts
    d = sources._read()
    d.get("sina", {}).pop("cooldown_until", None)
    sources._write(d)
    clean_gate()


def case_delete_bars():
    code = "fg"
    variety = [v for v in UNIVERSE if v.code == code][0]
    real, src = sources.fetch_intraday_chain(variety, "15")
    store.upsert_candles(code, "15", real, src=src)  # 重置到已知完整序列
    df = store.load_candles(code, "15")
    ts = df["time"].tolist()
    last_ts = ts[-1]
    now = datetime.fromtimestamp(last_ts) - timedelta(minutes=5)

    def sess(t):
        h = datetime.fromtimestamp(t).hour
        return "night" if h >= 21 else ("day" if 9 <= h <= 14 else None)

    tail = ts[-13:]
    run, runs = [], []
    for t in tail:
        if run and sess(t) == sess(run[-1]) and t - run[-1] == 900:
            run.append(t)
        else:
            if len(run) >= 7:
                runs.append(run)
            run = [t]
    if len(run) >= 7:
        runs.append(run)
    if not runs:
        check("删K用例：无≥7连续同场次bar，跳过", True)
        clean_gate()
        return
    victims = runs[0][2:6]
    with store.db() as conn:
        conn.execute("DELETE FROM candles WHERE code=? AND tf='15' AND ts IN (%s)" % ",".join("?" * len(victims)), (code, *victims))
    with mock.patch.object(md, "intraday_bars", side_effect=ConnectionError("模拟断网")):
        level, _ = integrity.gate(now)
    check("删K+断网(补不上)→must_stop", level == integrity.LEVEL_STOP, f"level={level}")
    clean_gate()
    d = sources._read()
    d.get("sina", {})["cooldown_until"] = 0
    sources._write(d)
    with mock.patch.object(md, "intraday_bars", return_value=df):  # 模拟健康源持有被删bar
        level, _ = integrity.gate(now)
    check("删K+健康源(回补后)→可继续", level in (integrity.LEVEL_OK, integrity.LEVEL_CONTINUE), f"level={level}")
    restored = store.load_candles(code, "15")
    check("K线已回补", restored is not None and len(restored) >= len(df), f"rows={0 if restored is None else len(restored)} >= {len(df)}")
    store.upsert_candles(code, "15", df)  # 精确还原
    clean_gate()


def case_timestamp_tamper():
    p = store.STATE_DIR / "ingest_anomalies.json"
    p.write_text('[{"ts": "' + datetime.now().isoformat(timespec="seconds") + '", "code": "fg", "tf": "15", "bad": [1]}]', encoding="utf-8")
    level, issues = integrity.gate(FAKE_NOW)
    check("改时间戳(入库异常)→must_stop", level == integrity.LEVEL_STOP and any("倒退" in i or "重复" in i for i in issues), f"level={level}")
    clean_gate()


def case_extreme_and_rollover():
    code = "fg"
    df = store.load_candles(code, "D1")
    last = df.iloc[-1].copy()
    prev_close = float(df["close"].iloc[-2])
    # 封板：高低同价=涨停
    locked = last.copy()
    locked["high"] = locked["low"] = locked["close"] = prev_close * 1.06
    store.upsert_candles(code, "D1", pd.DataFrame([locked]))
    s, _, _ = integrity.series_quality(code, "D1", FAKE_NOW)
    check("极端波动封板→must_stop", any("封板" in x for x in s), str(s[:2]))
    # 换月：开盘跳空>=0.8*停幅
    roll = last.copy()
    roll["open"] = prev_close * 1.05
    roll["high"] = roll["open"] * 1.01
    roll["low"] = roll["open"] * 0.99
    roll["close"] = roll["open"]
    store.upsert_candles(code, "D1", pd.DataFrame([roll]))
    s, _, _ = integrity.series_quality(code, "D1", FAKE_NOW)
    check("主力换月跳空→must_stop", any("换月" in x for x in s), str(s[:2]))
    store.upsert_candles(code, "D1", pd.DataFrame([last]))  # 还原
    clean_gate()


class JumpBackend:
    """价格快速跑动：超出滑点容忍→撤单重挂→再超→放弃。"""
    def __init__(self):
        self.sends = 0
        self.price = 100.0
        self.state = {"status": "pending"}
    def connected(self): return True
    def market_price(self, s):
        self.price += 5.0  # 每次查询跳5元，远超2跳容忍
        return self.price
    def send_limit(self, i, p): self.sends += 1; return f"o{self.sends}"
    def order_state(self, o): return dict(self.state)
    def cancel(self, o): self.state = {"status": "cancelled"}; return True
    def affordable_volume(self, i, p): return 1


class FastClock(executor.Clock):
    def __init__(self): self.t = 0.0
    def time(self): return self.t
    def sleep(self, s): self.t += s


def case_slippage_chase():
    b = JumpBackend()
    r = executor.execute_with_protection(b, executor.OrderIntent("fg", "long", "open", 1, 100.0), executor.ExecParams(fill_timeout=1, max_chase=2), FastClock())
    check("极端滑点→撤单重挂后放弃", r.status == "abandoned" and any("cancel_requote" in a for a in r.actions), str(r.actions))
    check("重挂次数受限不超仓", b.sends <= 3, f"sends={b.sends}")


def case_startup_reconcile():
    import run_guardian
    executor._INFLIGHT["fg"] = "stale"
    run_guardian.recover()
    check("启动对账后才解在途锁", "fg" not in executor._INFLIGHT)


def main():
    case_network_cut()
    case_delete_bars()
    case_timestamp_tamper()
    case_extreme_and_rollover()
    case_slippage_chase()
    case_startup_reconcile()
    failed = [n for n, ok, _ in RESULTS if not ok]
    print(f"\n{len(RESULTS) - len(failed)}/{len(RESULTS)} 通过")
    if failed:
        print("失败:", failed)
        sys.exit(1)


if __name__ == "__main__":
    main()