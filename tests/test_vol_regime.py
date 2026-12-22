"""高波动状态过滤测试：开关/阈值判定/缓存。"""
from __future__ import annotations

import sys
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import workflow.settings as S
from workflow import vol_regime

FAILS = []


def check(name, cond):
    print(f"[{'OK' if cond else 'FAIL'}] {name}")
    if not cond:
        FAILS.append(name)


def main():
    vol_regime._CACHE.clear()
    with patch.object(vol_regime, "market_vol_snapshot", return_value=(0.02, 0.015, 61)):
        check("当前2%>阈值1.5%→禁止新开", vol_regime.market_vol_ok(["c", "cs"], today="2026-12-22") is False)
    vol_regime._CACHE.clear()
    with patch.object(vol_regime, "market_vol_snapshot", return_value=(0.01, 0.015, 61)):
        check("当前1%≤阈值1.5%→允许", vol_regime.market_vol_ok(["c", "cs"], today="2026-12-22") is True)
    with patch.object(S, "VOL_REGIME_FILTER_ENABLED", False):
        check("开关关闭→恒允许", vol_regime.market_vol_ok(["c", "cs"], today="2026-12-23") is True)
    vol_regime._CACHE.clear()
    calls = []
    with patch.object(vol_regime, "market_vol_snapshot", side_effect=lambda codes: (calls.append(1), (0.01, 0.015, 61))[1]):
        vol_regime.market_vol_ok(["c"], today="2026-12-24")
        vol_regime.market_vol_ok(["c"], today="2026-12-24")
    check("同日缓存只算一次", len(calls) == 1)
    print(f"=== vol_regime {len(FAILS)} 失败 ===")
    sys.exit(1 if FAILS else 0)


if __name__ == "__main__":
    main()