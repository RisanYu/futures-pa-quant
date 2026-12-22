# 01 系统架构审计（Stage 1，只读审计，不改业务代码）

审计日期：2026-12-22　|　审计范围：`E:\量化交易`（工作区）与 `E:\quant-publish`（GitHub 发布副本，head 211f9c2）
方法：目录扫描 + AST 依赖解析 + 关键文件通读（本会话前序已逐文件修改/测试过其中大部分）+ 实际运行核对（alpha_diagnostic / self_improve 已跑）。**所有"已实现"均以代码与运行证据为准，README 声明仅作对照。**

## 1. 实际检查的文件
- 规模：81 个 Python 文件 / 12,754 行（不含外部仓库 AlphaMaster）；`workflow/` 34 个模块；`tests/` 26 个脚本。
- 主要通读：`workflow/nodes.py`(1143 行)、`graph.py`、`risk.py`(313)、`broker.py`(336)、`pa_bridge.py`(415)、`ablation.py`(293)、`parallel.py`(237)、`execution.py`、`guardian.py`、`position_mgmt.py`、`entry_plan.py`、`rollout.py`、`integrity.py`、`store.py`(254)、`market_data.py`(224)、`sources.py`、`data_quality.py`、`vol_regime.py`、`rollover.py`、`settings.py`、`review.py`(246)、`notify.py`(277)、`executor.py`(222)、`live_backend.py`(234)、`dashboard/server.py`(618)、`run_session.py`、`run_guardian.py`、`run_data_sync.py`、`watchdog.py`、`decision_audit.py`、`alpha_diagnostic.py`、`nightly_mine.py`、`validate_factors.py`。
- 配置/依赖：`requirements.txt`（仅存在于发布副本根目录，本机工作区缺失→见缺陷 P2-1）、`.env`（本机存在，已入发布 .gitignore）、`live_config.json`、`state/` 运行态。
- 依赖第三方（AST 统计）：numpy(23)、pandas(18)、**pa_agent(15, 上游 PA 编排器外部包)**、vnpy(10)、akshare(7)、requests(6)、filelock(6)、cryptography(4)、torch/model_core(AlphaMaster 外部仓库)、langgraph(1)、quantstats/matplotlib、vnpy_ctp(实盘后端)。

## 2. 系统架构（真实入口与进程拓扑）
```
计划任务(QuantTradingWatchdog) ──> watchdog.py（缺什么起什么、交易时段/夜间调度）
 │
 ├─ run_data_sync.py   常驻：新浪/东财多源切链→store(candles)→每日收盘 data_quality 换月复权
 ├─ run_session.py     常驻：交易时段每5分钟一轮 → 子进程 run_workflow.py --intraday（开盘首轮 --open-fast）
 │      └─ LangGraph 工作流（graph.py）：load_data→sr_scan/alpha_signal→pa_analysis→long/short_screen→portfolio→execute
 ├─ run_guardian.py    常驻：3秒轮询：止损/止盈/1m确认条件单/动态缺口闸/追踪止损/保本线与杠杆强平/实盘镜像(live_risk_tick)
 ├─ run_daily_close.py 收盘：run_workflow(日线) + loss_review；周末 run_weekend_sim.py 历史回放
 ├─ nightly_mine.py / nightly_practice.py / train_wide_campaign.py：因子挖掘(AlphaMaster 外部仓库)、练习、宽品种训练
 ├─ self_improve.py    非交易时段：28 个套件回归 + profit_evidence 判定
 ├─ dashboard/server.py（本地 3000 + 公网 8443 TLS）与 qq_bot_adapter.py 通知
 └─ 研究脚本：study_*.py、drawdown_replay.py、portfolio_study.py、alpha_diagnostic.py、loss_review.py
```

## 3. 核心数据流
```
akshare/新浪(主力连续日线/15m/1m)+东财交叉校验
  → market_data/sources 切链 → store.upsert_candles(SQLite candles) → data_quality 比例后复权+坏点清洗(D1, 每日重做)
  → load_data(完整性闸 integrity.gate：缺根/混源/重复/时间戳) → sr_scan(支撑阻力) ‖ alpha_signal(AlphaMaster 因子仓位)
  → pa_analysis(DeepSeek 紧凑 15m PA 或收盘本地/DeepSeek；角色=signal 时 PA 优先候选) → long/short_screen(规则源 tail/reentry/factor + PA 覆盖；摩擦门槛/1.5ATR 止损/rollout/高波动过滤在 execute)
  → portfolio(经理 LLM 或开盘/故障时确定性 _rule_manager) → execute(execution.resolve_target 共享核心；broker 模拟成交；funnel_log 埋点；实盘镜像 parallel.mirror_live)
  → PaperBroker(state/paper_account.json) → store.sync_fills(DB fills) → review/loss_review/decision_audit/dashboard
```
两条正交风控：① 决策时（execute/resolve_target：摩擦门槛/风险预算/名义/保证金/保本线/记分卡/波动状态）；② 持仓时（guardian：实时止损止盈/追踪/缺口/杠杆/保本线/1m 确认）。实盘（`parallel.py`+`executor.py`+`live_backend.py`）与模拟共用 `resolve_target`，但实盘有独立账户/独立保本线下限4500/90%棘轮/限1手/报备 guard。

## 4. 核心模块功能与实现状态
| 模块 | 功能 | 状态 |
|---|---|---|
| workflow/graph.py + nodes.py | LangGraph 8 节点：加载/结构/因子/PA/多空筛选/经理/执行 | 已实现；nodes.py 为 1143 行单体（高风险维护点） |
| workflow/risk.py | 风险预算、position_limits、choose_leverage、floor 棘轮(30% 默认开)、gap 动态闸、enforce_caps | 已实现；12-22 回滚为标准档 |
| workflow/broker.py | 模拟撮合（净目标差分、滑点手续费、同根双触 1m 顺序解析、跳空开盘价成交） | 已实现 |
| workflow/pa_bridge.py | 上游 pa_agent 编排器适配、analyze_compact（规则在前行情置底）、schema 校验守卫 | 已实现，依赖外部 pa_agent 包 |
| workflow/ablation.py | 离线基线/消融边缘/LLM 角色单向锁；stop_cooldown_active | 已实现 |
| workflow/rollout.py | 蒙特卡洛路径规划（TTL 成交感知） | 已实现；日线尾巴源已禁用其 veto（块 bootstrap 偏差已知） |
| workflow/execution.py | sim/live 共享 resolve_target | 已实现 |
| workflow/guardian.py + position_mgmt.py | 独立持仓风控：止损止盈/1m确认/追踪(1R 后 2×D1ATR)/缺口/保本线 | 已实现 |
| workflow/integrity.py + data_quality.py | 数据完整性闸 + 换月比例复权/坏点清洗（每日 sync 重做） | 已实现；12-21 修复被 sync 覆盖问题 |
| workflow/vol_regime.py / rollover.py | 高波动过滤(截面 ATR%>80分位停开仓) / 主力合约与换月窗口 | vol_regime 已接入；rollover 仅规则+测试未接实盘 |
| workflow/parallel.py + executor.py + live_backend.py | 实盘镜像(先平后开拆步)、CTP/SimNow 保护式执行、对账、ghost-safe、报备 guard | **部分验证**：仅 mock/单元测试，未接真实 CTP（待实盘预检） |
| workflow/review.py / store.py / decision_audit.py | 复盘配对、决策表、全链路审计 | 已实现 |
| dashboard/server.py + index/review/training.html | 监控/复盘/热力图/基准对照/运行状态 | 已实现，token 鉴权公网 TLS |
| studies/alpha_diagnostic/loss_review | 离线研究与诊断（只读） | 已实现 |
| 期权类策略 / 跨期套利 | 无 | 未实现（期权数据 akshare 接口存在但未接入） |

## 5. 模块依赖与环
- `workflow` 内实际存在 1 个导入环：`market_data ↔ sources`（函数内局部 import 形成，模块加载期不爆炸，但属结构环：market_data.fetch 兜底调用 sources，sources 又用 market_data 辅助）。
- `nodes.py` 扇出 20 个内部模块（依赖中心，任何改动影响面大）；`graph.py` 依赖 nodes；`parallel.py` 与 `nodes.py` 共享 `execution.resolve_target`（12-19 抽出的反错配核心）。
- 无其他跨模块循环；`pa_bridge → pa_agent(外部)` 与 `alpha_worker → AlphaMaster(外部仓库)` 是两处外部强依赖。
- 依赖清单：仅发布副本有 `requirements.txt`（未锁定版本号），本机工作区无 `pyproject/requirements`；测试为自研脚本（未用 pytest，venv 未装 pytest）。

## 6. 已实现 / 部分实现 / 未实现 / 待验证
- **已实现并经实际运行/回归验证**：模拟盘全链路、tick 级守护风控、复权与完整性、共享目标解析、追踪止损、PA 决策层+反向反手、因子独立源、波动状态过滤、审计/诊断/周报/告警、28 套件自改进回归（本会话多次全绿）。
- **部分实现**：实盘镜像与执行（未接真实柜台）；宽品种训练战役（运行中、结果未回填策略池）；事件驱动/分钟级 tick 合成（仅 1m 轮询，无逐笔）。
- **未实现**：期权/跨期策略、CTP 实盘预检脚本固化、统一策略晋级状态机、独立风控席位 UI。
- **待验证**：真实 CTP 断线重连/报单回报时延、公网 dashboard 在运营商网络可达性、`pa_agent` 上游升级兼容性。

## 7. 关键缺陷与高风险代码位置（Stage 1 初筛，Stage 2 将给完整 P0–P3）
| 级别 | 位置 | 问题 | 现状 |
|---|---|---|---|
| P1 | workflow/nodes.py `_execute_locked`/`_screen` | 历史决策未持久化逐层 reject_reason，漏斗不透明（本次审计 Day1 已补前向 funnel_log） | 已加埋点，历史无法回填 |
| P1 | 本机工作区根目录 | 缺 `requirements.txt`/锁定版本（仅发布副本有且未 pin），重装环境不可复现 | 待修（P2 级工程债） |
| P1 | workflow/parallel.py + live_backend.py | 实盘路径只有 mock 测试、无真实 CTP 验证；12-22 刚修反手镜像错单 | 必须 CTP 预检后才能接真钱 |
| P1 | market_data↔sources 环 + nodes.py 1143 行单体 | 维护风险：改一处影响大，导入期局部依赖隐蔽 | 待拆分（审计后） |
| P2 | dashboard/server.py 618 行单文件 | 路由/业务混杂、无 API schema | 可维护性 |
| P2 | 缺 `.env.example` 与配置校验 | 新部署易配错；live_config.json 在目录内（git 已 ignore） | 文档/模板 |
| P2 | pa_agent / AlphaMaster 外部包无版本 pin | 上游变更可破坏 pa_bridge/alpha_worker | 待固定 commit |
| P3 | tests 非 pytest、无覆盖率 | 回归靠 self_improve 套件（已 28 个，够用但不标准） | 可逐步迁移 |

## 8. 结论（已证实事实 / 代码推断 / 待验证）
- 【已证实】系统是**单机多进程 + SQLite + 文件锁**架构；模拟盘闭环完整、可运行、可审计；所有关键常量为 git 审计的锁定常量；test 套件全绿。
- 【代码推断】收益瓶颈在**信号夏普与本金/保证金约束**；`nodes.py` 集中度与外部依赖是最大的工程脆点；实盘路径未经真实验证。
- 【待验证】真实 CTP 行为、真实滑点与成交率、公网部署稳定性。
- 【商业建议】见 Stage 4；高独立性、可脱离交易账户交付的模块优先：`decision_audit/alpha_diagnostic`（数据与决策诊断类）、复盘报告生成（review+weekly_report+loss_review）、dashboard 监控壳。
