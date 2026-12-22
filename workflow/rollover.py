"""主力合约选择与换月规则（借鉴 B 站课程：53-实盘中的合约选择 / 7-连续vs指数 / 72-后复权）。

职责分离：回测用指数/复权主力连续（见 workflow/data_quality 比例后复权）；实盘只做成交量最大的具体月份合约，
换月以当日成交量/持仓最大为准，并按品种活跃月提前进入换月窗口检查。
"""
from __future__ import annotations

from datetime import date

# 各品种主力活跃月份（近似，交割月前移仓）：农产品/化工 1-5-9；螺纹 1-5-10
ROLL_MONTHS: dict[str, tuple[int, ...]] = {
    "c": (1, 5, 9), "cs": (1, 5, 9), "m": (1, 5, 9), "rm": (1, 5, 9),
    "ma": (1, 5, 9), "ta": (1, 5, 9), "fg": (1, 5, 9), "sa": (1, 5, 9),
    "ur": (1, 5, 9), "v": (1, 5, 9), "rb": (1, 5, 10), "sr": (1, 5, 9),
}


def next_roll_month(code: str, today: date) -> tuple[int, int]:
    """下一个主力活跃月 (year, month)。"""
    months = ROLL_MONTHS.get(code, (1, 5, 9))
    for m in months:
        if m > today.month:
            return today.year, m
    return today.year + 1, months[0]


def roll_window(code: str, today: date) -> bool:
    """是否处于换月检查窗口：主力活跃月的前一个月的 1~10 日。"""
    y, m = next_roll_month(code, today)
    prev = date(y, m, 1).toordinal() - 1  # 活跃月前一日所在月
    prev_month = date.fromordinal(prev)
    return today.year == prev_month.year and today.month == prev_month.month and today.day <= 10


def roll_checklist(today: date) -> list[str]:
    """今天需要检查移仓的品种（换月窗口内的）。"""
    return sorted(c for c in ROLL_MONTHS if roll_window(c, today))


def pick_main(contracts: dict[str, float]) -> str | None:
    """实盘主力合约 = 当日成交量最大的具体月份合约。contracts: {合约代码: 成交量}。"""
    if not contracts:
        return None
    return max(contracts.items(), key=lambda kv: kv[1])[0]