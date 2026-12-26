"""夜盘识别回归：风控守护夜盘在线、合约夜盘归属（周五夜盘归周一）、无夜盘品种不误判、支撑阻力缺失降级。"""
from __future__ import annotations

import sys
import tempfile
from datetime import datetime, time
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import run_guardian
import run_session
from workflow import contracts, nodes

FAILS = []


def check(name, cond):
    print(f"[{'OK' if cond else 'FAIL'}] {name}")
    if not cond:
        FAILS.append(name)


def main():
    # 1) 风控守护在线时段：日盘 + 夜盘
    from datetime import date as D
    with patch.object(run_guardian, "is_trading_day", return_value=True):
        check("守护 21:30 夜盘在线", run_guardian.trading_now(datetime(2026, 12, 24, 21, 30)) is True)
        check("守护 09:30 日盘在线", run_guardian.trading_now(datetime(2026, 12, 24, 9, 30)) is True)
        check("守护 15:30 收盘后不在线", run_guardian.trading_now(datetime(2026, 12, 24, 15, 30)) is False)
        check("守护 20:59 开盘前不在线", run_guardian.trading_now(datetime(2026, 12, 24, 20, 59)) is False)
        check("守护 23:00 夜盘结束不在线", run_guardian.trading_now(datetime(2026, 12, 24, 23, 0)) is False)
    with patch.object(run_guardian, "is_trading_day", return_value=False):
        check("非交易日 21:30 不在线", run_guardian.trading_now(datetime(2026, 12, 26, 21, 30)) is False)
    check("run_session 夜盘开关生效", run_session.in_session(time(21, 30), True) is True
          and run_session.in_session(time(21, 30), False) is False)

    # 2) 合约夜盘归属：周五夜盘属于周一交易日
    trading = {"2026-12-24", "2026-12-25", "2026-12-28", "2026-12-29"}

    def fake_is_td(d):
        return d.strftime("%Y-%m-%d") in trading

    with patch.object(contracts, "is_trading_day", side_effect=fake_is_td):
        mon = contracts.sessions_for("m", datetime(2026, 12, 28, 10, 0))
        check("周一交易日包含周五夜盘", any(s == datetime(2026, 12, 25, 21, 0) for s, _ in mon))
        fri_night = datetime(2026, 12, 25, 21, 30)
        check("周五夜盘 m 在交易中", contracts.in_session("m", fri_night) is True)
        check("玉米无夜盘不误判", contracts.in_session("c", fri_night) is False)
        check("周五夜盘同场次连续", contracts.same_session("m", datetime(2026, 12, 25, 21, 0), datetime(2026, 12, 25, 21, 15)) is True)
        check("假期周五不算夜盘", contracts._own_night("m", datetime(2026, 1, 2, 21, 30)) is None or fake_is_td(D(2026, 1, 2)))

    # 3) 支撑阻力外部仓库缺失时 sr_scan 降级为空，不抛异常
    tmp = Path(tempfile.mkdtemp())
    with patch.object(nodes, "SR_REPO", tmp):
        out = nodes.sr_scan({})
        check("SR 缺失返回空结构位", out == {"levels": {}, "levels_intraday": {}})

    print(f"=== night_session {len(FAILS)} 失败 ===")
    sys.exit(1 if FAILS else 0)


if __name__ == "__main__":
    main()
