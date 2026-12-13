# CTP / SimNow 依赖与接入说明

本仓库**不附带任何编译好的 CTP 二进制（.dll/.so）**，全部通过 pip wheel 提供，避免供应链与平台兼容问题。

## 依赖

| 包 | 版本 | 说明 |
|---|---|---|
| vnpy | >=4.0 | 事件引擎/主引擎/网关接口 |
| vnpy_ctp | >=6.7 | CTP 柜台封装；**仅提供 cp313 wheel**，故必须 Python 3.13 |

```bash
py -3.13 -m venv .venv
.venv\Scripts\activate
pip install -r requirements-live.txt
```

- Windows：wheel 自带 `thostmduserapi_se.dll / thosttraderapi_se.dll`，无需自行编译。
- Linux：vnpy_ctp 提供 manylinux wheel（.so）；若你的发行版 glibc 过旧需自行编译 CTP API 并替换，参考 vnpy 文档。
- 不要混用 openctp / 自行编译的 .so 与 pip wheel，ABI 不一致会段错误。

## SimNow 仿真

1. https://www.simnow.com.cn 注册，获取 investorid / password（经纪商 9999）。
2. 交易/行情前置（电信/移动按网络选）：
   - 交易 `180.168.146.187:10130`，行情 `180.168.146.187:10131`（第一套）
   - 备用 `180.168.146.187:10131` 等，见 SimNow 官网「前置地址」。
3. `live_config.json` 的 `setting` 填：用户名/密码/经纪商代码/交易服务器/行情服务器/产品名称=`simnow_client_test`/授权编码=`0000000000000000`/柜台环境=仿真。
4. **contracts 映射必填**：品种代码→真实合约（如 `fg→FG601`）。主连代码（FG0）不能报单，未配置映射直接拒单。

## 实盘

1. 期货公司开户（AA 级如国泰君安/中信建投等）。
2. **程序化交易报备**：先向期货公司报备程序化策略与接入方式，获批后才可实盘下单（监管要求）。
3. 拿实盘前置地址与授权编码（appid/authcode），替换 setting；`environment="live"`、`enabled=true`、`allow_trading=true` 逐步放开。
4. 接通后自动启用：5s 定时对账、10s 柜台强制同步、在途报单锁、2跳滑点撤单重挂、无回执不补单。

## 常见坑

- 登录成功但下单拒「合约不存在」→ contracts 映射用了主连或过期月份。
- 平今拒单 → 上期所平今手续费/限制，执行层会自动改平昨或放弃。
- 断连 → 超过宽限期进入 HALTED，止损意图入队，重连对账后执行；不会盲发。