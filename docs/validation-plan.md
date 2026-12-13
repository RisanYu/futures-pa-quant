# 验证路线：工程归零 → SimNow → 极小资金实盘

原则：**先归零工程问题，再谈策略优化。不因一周盈亏动参数**——盈利不急着上实盘，亏损不乱改 PA 规则。

## 阶段0 模拟盘故障注入（已自动化，可重复跑）

```bash
python tests/test_fault_injection.py   # 断网/删K/改时间戳/极端波动/换月/滑点/启动对账
python tests/test_scenarios.py         # 换月跳空+封板 穿过 止损/风控/闸门
python tests/test_executor.py          # 拒单/断连/滑点/在途锁/ghost-safe
```

故障矩阵与预期：

| 注入 | 预期 | 实测 |
|---|---|---|
| 断网（源函数 raise） | 日线/分钟落本地同源兜底；报价过期→must_stop | PASS |
| 删K + 断网（补不上） | must_stop（禁止新开仓） | PASS |
| 删K + 健康源（回补） | degraded_continue / ok | PASS |
| 改时间戳（入库头部回退） | must_stop | PASS |
| 极端波动封板 | must_stop；止损按封板价成交 | PASS |
| 主力换月跳空 | must_stop；止损按跳空开盘价成交 | PASS |
| 价格跑动超滑点容忍 | 撤单重挂≤max_chase 后放弃，不超仓 | PASS |
| 杀进程 | 看门狗10分钟内拉起；guardian 重启先对账再解在途锁 | PASS |
| 触保本线 | 强制清仓 | PASS |

注入清理约定：只用临时代码（zz）或"先快照后精确还原"，**禁止 LIKE 模糊删除**（曾误删 ta 分钟线）。

## 阶段0.5 盈利证据与"真回撤"压测（半个月不够的部分）

```bash
python drawdown_replay.py     # 真实历史最大回撤/逼空段穿过风控（非合成）
python profit_evidence.py     # 四块证据汇总 + 放行门槛判定（如实报"未证明"）
```

- **LLM 孤立（消融）**：nightly_practice 每个历史场景同时记一条无LLM基线（规则候选+rollout闸门，零token），
  同场景配对比较真实后续盈亏 → `edge = LLM - 基线`。配对≥30 且 edge≥0 才认为 LLM 层有正贡献。
- **真回撤**：回放各品种史上最大20日回撤/逼空段。曾发现 **2%止损约束不了跳空/封板缺口**（24段11段击穿保本线）；
  最终语义：**缺口不安全品种（一手全跌停缺口>当日风险预算）只做日内、14:50 强制平隔夜**（nodes/guardian），
  日内仍由止损管；回放按日内_only 复跑 0 次击穿、最大权益回撤 0.92%。
- **并行双账户（先 SimNow 再极小实盘）**：`workflow/parallel.py` 同一决策流喂 全尺寸模拟盘 + 极小实盘/SimNow；
  实盘独立账户 live_account.json / 独立条件单 / 独立保本线 LIVE_FLOOR=4500 / 一键停 live_halt.json；
  实盘故障/断连/触底线只影响实盘，模拟盘继续攒证据。**90天/200笔/消融门槛 = 加仓门槛**：
  未全满前实盘最多 1 手（LIVE_MAX_LOTS_PRE_PROOF），全满后才放大到 POST_PROOF。
  路线：SimNow 并行跑一周零事故 → 开 1 手实盘并行 → 门槛全满才加仓。测试 tests/test_parallel.py。
- **放行门槛**（profit_evidence 全满足才谈实盘）：OOS采用≥6且均净>0；消融配对≥30且edge≥0；
  真实回放射保本线0次；模拟平仓≥200笔或观察≥90天。**半个月模拟不足以证明盈利，判定如实为"未证明"。**
- **90 天为最优先缺口**：观察起点持久化于 `state/observation_start.json`，profit_evidence 报天数/预计达标日；
  看门狗+计划任务保证无人值守跑满，期间不因单周盈亏调参数。
- **LLM 角色自动降级**：消融配对≥30 且 edge≤0（规则不输LLM）→ 写 `state/llm_role.json role=explanation`，
  候选改由规则基线+rollout闸门生成，PA/LLM 只作解释附件不碰信号（`nodes._screen` 按 effective_role 切换）；
  edge>0 才保留信号权。切换推 QQ 告警。测试见 tests/test_llm_role.py。
- **开关三锁**：①**单向棘轮**——降级后不自动爬回，回升唯一路径 `python llm_role.py --promote --by 人 --reason 理由`；
  ②**阈值锁定**——`ABLATION_MIN_PAIRS=30 / ABLATION_EDGE_MAX=0.0`、指标=全量累积配对平均盈亏差(含摩擦)、
  窗口=expanding 不滚动，均为 ablation.py 常量，**不可 env 热改**，改常量必须 git 提交；
  ③**审计**——`state/llm_role_audit.jsonl` 记 谁/何时/改前/改后/理由/当时阈值；git 提交本身即阈值变更审计。

## 阶段1 模拟盘覆盖两类必炸场景

- **主力换月**：回放含换月跳空的序列，验证止损按开盘价成交、闸门 must_stop、不产生新候选、账户不被错误强平。
- **极端波动**：封板/连续跳空序列，验证止损/止盈触发、滑点追单上限、保本线清仓、复盘 MFE/MAE 记录完整。
- 每周周报（weekly_report）检查回撤/滑点/延迟，但**不用它调参数**。

## 阶段2 SimNow 真实 CTP 协议（工程稳定后）

1. `live_config.json` environment=simnow、enabled=true、contracts 映射必填、`程序化已报备` 仿真可置 true。
2. 测报单/成交/撤单状态机：限价挂单→部分成交→撤单→重挂；断连→HALTED→重连对账；无回执→ghost-safe 不补单。
3. 验证 5s 定时对账 + 10s 柜台强制同步 + 启动对账顺序（先查委托/成交/持仓→对账本地→最后解在途锁）。
4. 跑满一个交易周，记录接口延迟/滑点/拒单分类分布。

## 阶段3 极小资金实盘（最后才考虑）

前置条件（全部满足才放开）：
- 期货公司开户 + **程序化交易报备**获批（`setting.程序化已报备=true`，否则报单被拒）。
- 阶段2 状态机零事故跑满一周；故障注入全 PASS；看门狗/对账/自愈实测通过。
- 资金极小（如一手保证金级别），`allow_trading` 逐步放开，MAX_LOTS=1 起步。
- 仍保留 2% 止损 / 20% 现金 / 固定保本线；任何工程告警未归零不放开。

## 不做的事

- 不因单周盈亏修改 PA 提示词/阈值/rollout 参数。
- 不在工程问题未归零时接实盘。
- 不混拼异源K线、不用未收盘bar生成候选、不在 must_stop 时开新仓。