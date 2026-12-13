"""只登录并查询账户、持仓、合约，不下任何委托。

用法：
    python check_live_connection.py          使用 live_config.json 里的 sim 段
    python check_live_connection.py --live   使用 live 段
"""
from __future__ import annotations

import argparse
import json
import time
from pathlib import Path

from vnpy.event import EventEngine
from vnpy.trader.engine import MainEngine
from vnpy.trader.event import EVENT_LOG
from vnpy_ctp import CtpGateway

ROOT = Path(__file__).resolve().parent


def main() -> None:
    parser = argparse.ArgumentParser(description="CTP 连接测试：只查询，不下单")
    parser.add_argument("--live", action="store_true", help="使用实盘参数而不是仿真参数")
    args = parser.parse_args()

    config = json.loads((ROOT / "live_config.json").read_text(encoding="utf-8"))
    section = config["live"] if args.live else config["sim"]
    if not section.get("user_id") or not section.get("td_address"):
        print("请先填写 live_config.json 中对应环境的账号和前置地址")
        return

    event_engine = EventEngine()
    main_engine = MainEngine(event_engine)
    main_engine.add_gateway(CtpGateway)
    event_engine.register(EVENT_LOG, lambda event: print("[接口日志]", event.data.msg))

    setting = {
        "用户名": section["user_id"],
        "密码": section["password"],
        "经纪商代码": section["broker_id"],
        "交易服务器": section["td_address"],
        "行情服务器": section["md_address"],
        "产品名称": section["app_id"],
        "授权编码": section["auth_code"],
        "柜台环境": section.get("counter_env", "实盘"),
    }
    print(f"正在连接 {'实盘' if args.live else '仿真'}：{section['td_address']}")
    main_engine.connect(setting, "CTP")

    deadline = time.time() + 40
    while time.time() < deadline and not main_engine.get_all_accounts():
        time.sleep(1)

    accounts = main_engine.get_all_accounts()
    if not accounts:
        print("\n未收到账户信息，登录未成功。常见原因：")
        print("  1. 产品名称或授权编码不对（需程序化报备后由期货公司提供）")
        print("  2. 前置地址不对，或当前处于结算时段（期货公司前置在盘后一段时间会关闭）")
        print("  3. 尚未开通 CTP 接口权限")
        print("  4. 账号或密码错误")
    else:
        print("\n登录成功。")
        for account in accounts:
            print(f"  账户 {account.vt_accountid}：余额 {account.balance:.2f}，可用 {account.available:.2f}，占用保证金 {account.margin:.2f}")
        positions = main_engine.get_all_positions()
        print(f"  持仓 {len(positions)} 笔")
        for pos in positions[:10]:
            print(f"    {pos.vt_symbol} {pos.direction.value} {pos.volume} 手，开仓价 {pos.price:.2f}")
        print(f"  已收到合约 {len(main_engine.get_all_contracts())} 个")
        print("\n本脚本没有下任何委托。确认无误后再谈实盘下单。")

    main_engine.close()


if __name__ == "__main__":
    main()
