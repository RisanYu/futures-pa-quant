> **⚠️ 本项目仅用于技术研究！实盘亏损、API 密钥泄露、账户被盗等一切后果自行负责！不构成任何投资建议！**

[![License: MITNC-1.1](https://img.shields.io/badge/License-MITNC--1.1-red.svg)](https://github.com/the-shop/mitnc/blob/v1.1/LICENSE)

# 期货 PA 智能体工作流（Futures PA Quant）

基于 **LangGraph** 的国内期货全自动量化工作流：**价格行为（PA）单图主决策** + 因子/日线结构仅做确认 + 统计 rollout 期望值评估 + 多层风控 + 多源行情故障切换 + 熔断保护 + 无状态风控守护 + QQ 推送黑匣子。默认跑**模拟盘**，实盘需完成期货公司开户与程序化交易报备后接入 CTP。

> ⚠️ 免责声明：本项目仅供学习与研究，**不构成任何投资建议**。期货交易带杠杆、风险极高，可能损失超过本金；模拟盘结果不代表实盘收益。实盘前务必完成开户与程序化报备。**作者不对任何实盘交易亏损、API 泄露或账户损失负责**（见 [LICENSE](LICENSE) 附加免责条款）。

![架构与数据流](docs/architecture.svg)

## 目录结构

```
├── run_workflow.py        单轮工作流（收盘日线 / --intraday 盘中）
├── run_session.py         交易时段守护：每10分钟一轮 + 间隔调度
├── run_guardian.py        独立无状态风控守护（止损止盈/条件单/柜台同步）
├── run_data_sync.py       行情采集：回填+盘中增量+心跳+交叉校验
├── run_health_monitor.py  健康监控：进程/权益骤降/断流/熔断 → QQ 告警
├── watchdog.py            看门狗：缺什么起什么（配合计划任务）
├── nightly_mine.py        夜间因子挖掘（AlphaMaster 续训，到点必停）
├── nightly_practice.py    夜间 AI 练习（历史窗口离线重做决策+打分）
├── validate_factors.py    因子双门槛回测（全样本+样本外）
├── weekly_report.py       周度资金曲线/回撤/滑点/延迟报告
├── qq_bot_adapter.py      QQ 官方机器人推送适配器
├── workflow/              核心：nodes/risk/broker/rollout/breaker/integrity/sources/store/…
├── dashboard/             监控网页（实时浮盈/K线/操作）+ 复盘/热力图
├── tests/                 执行层故障保护测试
└── examples/              配置示例（.env / QQ / notify / live）
```

## 1. 环境准备

- **Python 3.13**（vnpy_ctp 仅提供 cp313 wheel；纯模拟盘可不装 vnpy）。
- 创建虚拟环境并安装依赖：

```bash
py -3.13 -m venv .venv
.venv\Scripts\activate            # Windows
pip install -r requirements.txt   # 国内慢可加 -i https://mirrors.aliyun.com/pypi/simple/
# 实盘/ SimNow 才需要：
pip install -r requirements-live.txt
```

- 克隆三个上游策略仓库（本仓库不包含它们）：

```bash
git clone https://github.com/rosemarycox5334-debug/PA_Agent
git clone https://github.com/rosemarycox5334-debug/AlphaMaster
git clone https://github.com/rosemarycox5334-debug/Detect_support_and_resistance_levels
```

- 修改 `workflow/settings.py`：`REPOS` 指向上面三个仓库目录；`STORAGE`（数据/检查点大件目录）与 `DATA_DIR` 按需改；`PYTHON` 默认取当前解释器，也可用环境变量 `QUANT_PYTHON` 覆盖。

## 2. 配置 DeepSeek API（必需）

1. 打开 https://platform.deepseek.com 注册并充值。
2. 「API Keys」→ 创建密钥，复制 `sk-...`。
3. 复制 `examples/.env.example` 为项目根目录 `.env`，填入：

```ini
DEEPSEEK_API_KEY=sk-你的密钥
DEEPSEEK_BASE_URL=https://api.deepseek.com
```

模型默认 `deepseek-flash`（`settings.DEEPSEEK_MODEL`）。**密钥只放 `.env`，不要提交到 git**（`.gitignore` 已排除）。

## 3. 配置 QQ 机器人推送（可选但推荐）

1. https://q.qq.com 创建「QQ 机器人」，拿到 `AppID` 与 `AppSecret`。
2. 复制 `examples/qq_bot_config.example.json` 为 `state/qq_bot_config.json`，填 `app_id`/`app_secret`。
3. 获取你的 `openid`：先给机器人发一条私聊消息，适配器日志/回调里会带 `author.member_openid`/`user_openid`；或按官方文档用回调事件取。填到 `target.openid`。
4. 私聊主动消息需 24h 内互动；**群主动消息需群主在群设置开启「机器人主动在群聊内发言」**，否则报 40034105。
5. 启动：`python qq_bot_adapter.py --loop`（或 `--test` 发一条测试）。

`state/notify_config.json`（可选 webhook）见 `examples/notify_config.example.json`；不配 webhook 时适配器直接消费发件箱 `state/notify_outbox.jsonl`。

## 4. 风控参数（默认值，可按需改 settings.py）

| 参数 | 默认 | 含义 |
|---|---|---|
| INITIAL_CASH / PRINCIPAL | 5000 | 初始/每日本金（复利滚动） |
| PRINCIPAL_FLOOR | 4900 | 绝对保本线，固定不下移 |
| CASH_RESERVE_PCT | 20% | 永远保留的现金储备 |
| STOP_DISTANCE_PCT | 2% | 止损距离上限 |
| MAX_NOTIONAL_LEVERAGE | 4x | 阶段A名义杠杆上限 |
| PHASE_B_EQUITY / LEVERAGE / RISK | 20000 / 2x / 2% | 权益达标永久切阶段B |
| MAX_SLIPPAGE_TICKS | 2 | 最大滑点容忍跳数 |
| SESSION_INTERVAL_MIN | 10 | 盘中 LLM 轮询间隔 |
| GUARDIAN_POLL_SECONDS | 3 | 本地风控轮询间隔 |

## 5. 运行

```bash
python run_workflow.py                 # 收盘日线单轮
python run_workflow.py --intraday --pa-max 4   # 盘中单轮
python run_session.py                  # 交易时段常驻（自动按日历开休市）
python run_guardian.py                 # 独立风控守护（建议常驻）
python run_data_sync.py                # 行情采集常驻
python run_health_monitor.py           # 健康监控常驻
python watchdog.py                     # 看门狗自检拉起（配合计划任务每10分钟）
python nightly_mine.py                 # 夜间因子挖掘
python nightly_practice.py             # 夜间 AI 练习（限量场景控 token）
python weekly_report.py                # 周度报告
```

Windows 无人值守：用「任务计划程序」每 10 分钟调用 `watchdog.py`（操作=启动程序，参数=`-X utf8 watchdog.py`，起始于=项目目录），其余进程由看门狗拉起。参考 `docs/schtasks.md`。

监控网页：`python dashboard/server.py` → http://127.0.0.1:3000 ；复盘 `/review`。公网：`--public --tls`（8443+令牌，证书用 `issue_cert.py` 自签或 Let's Encrypt）。

## 6. 实盘 / SimNow（可选）

1. 期货公司开户 + **程序化交易报备**（先报备后交易）。
2. SimNow 仿真：https://www.simnow.com.cn 注册拿 broker/investor/password。
3. 复制 `examples/live_config.example.json` 为 `live_config.json`，填 `setting`（用户名/密码/经纪商/交易/行情服务器）与 `contracts`（**品种→真实合约代码映射，如 fg→FG601，必填否则拒单**），`enabled=true`。
4. 接通后自动启用：5s 定时对账、10s 柜台强制同步本地、在途报单锁、2跳滑点撤单重挂、无回执不补单。

依赖与前置地址详见 [docs/ctp-setup.md](docs/ctp-setup.md)（不附带编译二进制，全部 pip wheel；vnpy_ctp 仅 cp313）。

## 7. 数据源与可靠性

- 主源新浪/akshare（免费、无需 key）；备源东财仅交叉校验不混拼；本地 SQLite 同源累积兜底；报价缓存兜底但受时延闸门限制。
- 心跳连续3次短超时→主源 DOWN 冷却；完整性闸门（缺根/断流/异源混拼）→本轮 halt，连续3轮→当日停手。
- DeepSeek 熔断：连续失败开路→PA/经理/练习返回 wait/halt，**绝不因 LLM 失败而清仓**。
- 所有决策/成交/练习入库 `state/quant.db`，复盘页与热力图可审计。
- **合约/日历服务** `workflow/contracts.py`：夜盘归属下一交易日、小节休息、节假日、涨跌停/封板与换月疑似标记。
- **K线闭合硬条件**：仅收盘确认的K线进 sr_scan/PA/筛选；盘中形成中的bar只展示不生成候选。
- **入场精修（参考架构 B7）**：止损=15m ATR×1.5（受 `STOP_DISTANCE_PCT` 上限约束），目标=方向侧最近满足盈亏比≥`MIN_REWARD_RISK` 的 SR 结构位，无合格目标即拒绝、不臆造；限价/突破单成交前需最近一根**已收盘** 1m bar 触及入场价且收在有利一侧（多头下探收回/空头冲高回落），未确认继续等或过期。1m K线由 `run_data_sync.py` 每60s增量入库，guardian 只读库不发网络请求。PA 保留方向/下单类型/入场价主权。
- **闸门分级**：缺历史K回补后继续（degraded_continue）；混拼/时间戳倒退/重复K/换月/封板/断流→必须停（must_stop，禁止新开仓）。
- **启动对账顺序**：先查CTP当日委托/成交/持仓 → 与本地pending/账户对账 → 最后才解除在途锁。
- **按品种滑点**：`QUANT_SLIPPAGE_TICKS_<code>` 覆盖（玻璃/纯碱等最小变动价位不同）。
- **先 SimNow 不碰实盘**：`setting.程序化已报备` 未置 true 时实盘报单直接拒绝。

## 8. 测试与验证路线

```bash
python tests/test_executor.py          # 执行层拒单/断连/滑点/在途锁/ghost-safe
python tests/test_fault_injection.py   # 断网/删K/改时间戳/极端波动/换月/启动对账
python tests/test_scenarios.py         # 换月跳空+封板 穿过 止损/风控/闸门
```

验证路线（工程归零 → SimNow → 极小资金实盘；**不因单周盈亏调参数**）见 [docs/validation-plan.md](docs/validation-plan.md)。

盈利证据工具：`drawdown_replay.py`（真实历史回撤/逼空段压测）、`profit_evidence.py`（OOS+LLM消融+回撤+模拟样本四块证据与放行门槛）、
`workflow/ablation.py`（同场景 LLM vs 无LLM基线配对消融）。**半个月模拟不足以证明盈利；门槛未全满足前判定为"未证明"。**

## 9. Alpha 衰减与参数保护（开源边界）

开源的是**架构与风控工程**，不是"印钞参数"：

- 仓库内的提示词/阈值均为**研究预设**。真正的 edge 来自你自己的 PA 提示词、因子模型与参数调优；同质化使用同一预设会被市场反向收割。
- 关键 knobs 全部环境变量可覆盖，便于各自调参而不改代码：`QUANT_STOP_PCT`、`QUANT_CASH_RESERVE_PCT`、`QUANT_MAX_LEVERAGE`、`QUANT_DAILY_RISK_PCT`、`QUANT_MAX_SLIPPAGE_TICKS`、`QUANT_FACTOR_MIN_STRENGTH`、`QUANT_ROLLOUT_PATHS_*`。
- 交易经理提示词可用 `QUANT_PORTFOLIO_PROMPT_FILE` 指向**你自己的版本**覆盖研究预设。
- **训练产物不开源**：因子检查点 `*.pt`、`strategies/best_*.json`、账户/决策数据均在 `.gitignore` 排除，请自行训练。

## 10. 本地小模型混合推理（可选，省 token）

日线/筛选类调用交给本地 CPU 小模型，盘中决策与交易经理仍走 DeepSeek；本地服务不在时自动回退，不影响交易链路。

- 模型：Qwen3-4B-Instruct-2507 的 GGUF（Q4_K_M 约 2.5GB）。国内从 ModelScope 镜像 `unsloth/Qwen3-4B-Instruct-2507-GGUF` 下载最快。
- 运行时：直接用 llama.cpp 官方预编译包 `llama-bXXXX-bin-win-vulkan-x64.zip`（自带 CPU 后端，**无需编译器与 Vulkan SDK**），解压后由 `run_local_llm.py` 以 `-ngl 0` 纯 CPU 启动 `llama-server.exe`，OpenAI 兼容接口。
- 环境变量：`QUANT_LOCAL_LLM=0` 关闭；`QUANT_LOCAL_LLM_PORT`、`QUANT_LOCAL_LLM_PURPOSES`（默认 `daily,screen`）、`QUANT_LOCAL_LLM_THREADS`（默认8）、`QUANT_LOCAL_LLM_CTX`（默认8192）、`QUANT_LOCAL_MODEL_PATH`、`QUANT_LLAMA_SERVER_EXE`、`QUANT_LOCAL_LLM_MODEL`。
- 启动：`python run_local_llm.py`（看门狗在模型就绪且端口空闲时也会自启）；冒烟测速与 JSON 合格率：`python smoke_local_llm.py`。
- 选型实测（Xeon E3-1240 v5 4c/8t + 24GB DDR4-2133，`llama-bench` pp512 / tg128）：

  | 模型 / 配置 | 预填充 | 生成 | 权重内存 |
  | --- | --- | --- | --- |
  | Qwen3-30B-A3B Q4_K_M（CPU） | 17 t/s | 3.7 t/s | 17.3GB |
  | **Qwen3-4B Q4_K_M（CPU 8线程）** | 35 t/s | **5.05 t/s** | 2.3GB |
  | Qwen3-4B Q4_K_M（CPU 4线程） | 35 t/s | 3.87 t/s | 2.3GB |
  | Qwen3-4B Q3_K_M（CPU 8线程） | 31 t/s | 4.5 t/s | 1.9GB |
  | Qwen3-4B Q4_K_M（RX550 全上卡+共享内存） | 36 t/s | 2.07 t/s | 2GB显存+共享内存 |
  | Qwen3-4B Q3_K_M（RX550 offload 28层） | 26 t/s | 2.99 t/s | 部分显存 |

  MoE 在这台机器上没有速度优势，30B 还会把内存吃满导致整机换页并拖慢交易进程，故实时本地档用 4B；线程数 4→8 生成提速约 30%。
- GPU 结论（RX 550 2GB / Polaris，`uma:0 rebar:0 fp16:0 int dot:0 matrix cores:none`）：
  - **部分上卡更慢**：offload 28 层 tg 2.99 t/s，纯 CPU 4.47 t/s。量化矩阵乘要反量化成 fp32 再算，外加 PCIe 往返。
  - **显存/内存共用可行但更慢**：`-ngl 99` 不会因显存不足失败，装不下的权重进 WDDM 共享内存由 GPU 读，实测 tg 仅 2.07 t/s（强制 MMQ 量化核同样 2.07）。原因是该卡走 PCIe 3.0 **x8**（~8GB/s），低于内存带宽，而每生成一个 token 要把全部权重过一遍总线；预填充与 CPU 打平说明瓶颈是搬运不是算力。
  - 结论：这类老卡不必上；要真受益需 ≥8GB 显存且支持 fp16/点积的卡（届时可整模型驻留显存）。
- 并发注意：本地服务单槽（`-np 1`），日线档 12 品种若按 `PA_WORKERS=4` 并发会排队撞客户端超时，故 `pa_bridge.analyze_many` 对本地档自动降为串行，客户端超时 900s。
- 若改用 `llama-cpp-python` 源码编译：需 ≥0.3.9（vendored llama.cpp 才含 `qwen3moe`，0.3.2 会报未知架构）；Windows 无对应 wheel 时用 VS BuildTools + `CMAKE_ARGS=-DGGML_NATIVE=ON -DGGML_CPU=ON` + `--no-build-isolation`，服务端另需 `fastapi uvicorn pydantic-settings sse-starlette starlette-context`；24GB 机器跑 30B 必须关闭权重 repack（`use_extra_bufts=False`），否则权重会被再复制一份到匿名内存。
- 质量闸门：夜间练习对同一场景同时跑 DeepSeek 与本地（`practice.kind='local'`），`workflow.ablation.local_vs_deepseek()` 给出配对盈亏差，本地不输才放量。

## 11. 许可证

自有代码采用 **[MITNC-1.1（MIT + No Capture）](LICENSE)**：保留 MIT 式的使用/修改/分发/商用权利，同时将 Anthropic 及其关联方、Claude / Claude Code / ClaudeBot 等产品与爬虫排除在授权之外，并明确保留文本与数据挖掘权利（含 EU 2019/790 Art. 4(3)）；再分发须保留许可全文与 SPDX 标识（`LicenseRef-MITNC-1.1`）。这是 **source-available** 许可，不是 OSI 认证的开源许可；**无任何担保，作者不承担实盘亏损与密钥泄露责任**。

例外：`vendor/PA_Agent/` 为上游 PA_Agent 快照，沿用其原 **AGPL-3.0** 许可（见其 `LICENSE` 与 `SNAPSHOT_NOTES.md`），不剥离不重许可；本项目自有代码（`workflow/`、`run_*.py`、`dashboard/` 等）按 MITNC-1.1 授权。

## 常见问题

- akshare 接口改名：`futures_zh_min_sina` / `calendar_trade_date_hist_sina` / `futures_display_main_sina`（本仓库已用新名）。
- Windows 控制台 GBK 报错：统一加 `-X utf8`。
- 东财 push2 限流：自动冷却300s，期间走同源兜底，勿反复重试。
- pip 装 llama-cpp-python 报 MAX_PATH：把 sdist 自己解压到短目录（如 `E:\l\lcp`）再 `pip install <该目录> --no-build-isolation`，或开启 Win32 长路径后重装。
- 本地服务起不来先看 `state/local_llm.log`：`No module named uvicorn` 是 server 依赖没装；`unrecognized arguments --ctx_size` 是启动参数用了旧名（新版为 `--n_ctx` / `--n_threads`）。
- 端口占用：dashboard 关闭了 allow_reuse_address，重复启动会提示而非双绑。

## 克隆后快速启动（2026-12-22 补充）

1. 安装依赖：`pip install -r requirements.txt`（Python 3.13；纯模拟盘可不装 vnpy/CTP）。
2. 复制 `examples/.env.example` 为 `.env` 并填入你自己的 `DEEPSEEK_API_KEY`；QQ/通知/实盘配置均见 `examples/*.example.json`（仓库不含任何真实密钥或账户）。
3. 路径可按需覆盖：环境变量 `QUANT_STORAGE`（数据/大件目录，默认 `F:/量化交易` 不存在时回退仓库根）、`QUANT_PYTHON`（子进程解释器，默认当前解释器）。
4. 首次拉数据：`python run_data_sync.py --backfill`（公开源：新浪/东财/akshare）。
5. 跑一轮：`python run_workflow.py --intraday`；守护/调度见 `watchdog.py`/`run_session.py`。
6. PA 分析依赖的上游 PA_Agent 快照已内置在 `vendor/PA_Agent/`（AGPL-3.0，见其 LICENSE 与 SNAPSHOT_NOTES.md），无需再克隆上游；`AlphaMaster`（因子挖掘）与 `Detect_support_and_resistance_levels`（支撑阻力）两个外部仓库未随库分发，缺失时分别自动降级为「因子无信号」与「结构位为空」，不阻塞其余流程（会打印 WARN）。
7. **夜盘**：合约支持 21:00–23:00 夜盘（m/rm/ma/ta/fg/sa/v/rb/sr 有夜盘；c/cs/ur 无夜盘，不参与夜盘）。常驻请用 `python run_session.py --night`（日盘+夜盘轮询）配 `python run_guardian.py`（独立风控守护，日盘+夜盘均在岗，每 3 秒检查止损/移动止损/缺口保护）；数据同步常驻 `python run_data_sync.py` 也含夜盘。
8. 可选暂停 LLM：在 `state/llm_paused.json` 写入任意说明内容即暂停全部 LLM 轮询/夜间练习（只留规则守护），删掉该文件恢复。
9. 关于 `data/` 与 `records/`：`data/` 不入库，首次 `python run_data_sync.py --backfill` 会自动生成 `data/parquet/*.parquet`（目录可用 `QUANT_STORAGE` 改，默认 F:/量化交易 不存在时回退仓库根）；PA 的落盘记录在 `state/pa_records/`，运行时自动创建。仓库内置的 `vendor/PA_Agent/pa_agent/records/` 是 PA Agent 的记录代码模块（不是数据），无需手工准备。
