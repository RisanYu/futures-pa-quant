# PA_Agent 本地快照（上游仓库已不可克隆）

- 来源：本机快照 F:/量化交易/repos/PA_Agent（版本 v1.0.0，pyproject name=pa-agent）
- 快照日期：2026-12-22；上游 GitHub 已不可克隆，此为存档副本
- 脱敏：config/ 仅保留 *.example.json（占位符）；无真实 API key/token；剔除 qunyou 图片、logs、records 运行时数据与缓存（保留 pa_agent/records/ 下的 Python 记录模块，另建空目录 records/pending 与 logs/ 占位）
- 许可：AGPL-3.0（见同目录 LICENSE），版权归 PA Agent Team
- 用途：本仓库仅存档；futures-pa-quant 的 workflow/pa_bridge.py 以本地路径加载它

## pa_bridge 实际依赖的 API 面（供复用/抠取）
- `pa_agent.orchestrator.two_stage.TwoStageOrchestrator`（两阶段分析主入口；pa_bridge 子类化覆盖 `_stream_chat_resilient`）
- `pa_agent.ai.llm_client`：`AIReply` / `AIUsage`（回调结果结构）
- `pa_agent.ai.json_validator.JsonValidator`、`pa_agent.ai.prompt_assembler.PromptAssembler`、`pa_agent.ai.router.route_strategy_files`
- `pa_agent.config.settings.Settings`、`pa_agent.config.paths.{PROMPT_DIR,EXPERIENCE_DIR}`
- `pa_agent.records.experience_reader.ExperienceReader`、`pa_agent.records.pending_writer.PendingWriter`
- 上游 provider 适配模块（pa_bridge 以空壳 stub 屏蔽）：`pa_agent.ai.{gateway_pool,backup_channel,spare_lane,builtin_pool,qclaw_connector,workbuddy_connector,trae_connector,qoder_connector}`、`pa_agent.util.event_bus`
- 提示词语料：`prompt_engineering/`（人设、市场诊断框架、二元决策、通道识别/策略等）；上游全量 prompt 约 18 万 token，pa_bridge 盘中改用 `analyze_compact`（规则在前行情置底）
- 配置：`config/settings.example.json` 为模板；真实密钥存 `config/settings.json`（不入库，本快照无此文件）
