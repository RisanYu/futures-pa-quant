from __future__ import annotations

import os
import sys
from dataclasses import dataclass
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
# 大件（仓库/数据/检查点）放 F 盘，E 盘只留代码和状态；F 盘不存在时回退到 E
STORAGE = Path(os.environ.get("QUANT_STORAGE", "F:/量化交易"))
if not STORAGE.exists():
    STORAGE = ROOT
REPOS = STORAGE / "repos"
SR_REPO = REPOS / "Detect_support_and_resistance_levels"
ALPHA_REPO = REPOS / "AlphaMaster"
# 上游 PA_Agent 仓库：优先外部仓，否则用本仓库内置快照(vendor/PA_Agent)——克隆即可用
_pa_ext = REPOS / "PA_Agent"
_pa_vendor = ROOT / "vendor" / "PA_Agent"
PA_REPO = _pa_ext if _pa_ext.exists() else (_pa_vendor if _pa_vendor.exists() else _pa_ext)

DATA_DIR = STORAGE / "data" / "parquet"
STATE_DIR = ROOT / "state"
ALPHA_WORK_DIR = STORAGE / "alpha_work"
PA_RECORDS_DIR = STATE_DIR / "pa_records"
PAPER_ACCOUNT_PATH = STATE_DIR / "paper_account.json"
# 并行实盘/SimNow 独立账户：与模拟盘完全隔离（状态/锁/条件单/底线/开关）
LIVE_ACCOUNT_PATH = STATE_DIR / "live_account.json"
LIVE_PENDING_PATH = STATE_DIR / "live_pending.json"
LIVE_INITIAL_CASH = 5000.0
LIVE_FLOOR = 4500.0                              # 实盘独立保本线下限（10%容忍），与模拟隔离；随滚存本金成正比上移
LIVE_FLOOR_PCT = 0.10                            # 实盘保本线 = 滚存本金 × (1-该比例)，只升不降（人工批准2026-12-18）
LIVE_MAX_LOTS_PRE_PROOF = 1                    # 证据门槛未全满前实盘最多1手
LIVE_MAX_LOTS_POST_PROOF = 2                   # 门槛全满后放大上限（加仓门槛=90天/200笔/消融）
LIVE_HALT_PATH = STATE_DIR / "live_halt.json"  # 一键停实盘，不影响模拟盘

# 基础解释器带有 GUI 依赖，各子进程用 -X utf8 避免 GBK 控制台解码错误
PYTHON = os.environ.get("QUANT_PYTHON") or sys.executable  # 克隆后默认用当前解释器

TIMEFRAME = "D1"

INITIAL_CASH = 5000.0
# 起始本金；每交易日开盘时滚动为上一交易日收盘权益（利润复利）
PRINCIPAL = 5000.0
# 绝对底线：下限固定不随亏损下移；随滚存本金成正比上移（人工批准2026-12-18），只升不降
# 初始下限=初始本金×(1-30%)：2%的4900会被第一笔正常止损触线停摆，与30%容忍度矛盾
PRINCIPAL_FLOOR = 3500.0
# 当日风险预算 = 当日本金 × 该比例，且不得超过权益高出底线的部分
DAILY_RISK_PCT = 0.12                       # 标准档(2026-12-22回滚): 日风险预算=本金×12%
# 最小一手：单手续损≤该权益比例时，即使超日预算也允许开1手（无杠杆小账户务实档）
MIN_LOT_RISK_PCT = 0.12                     # 标准档: 单笔风险墙=权益×12%
PRINCIPAL_PATH = STATE_DIR / "principal.json"
# 全部持仓名义市值 ÷ 权益 的上限（阶段 A）
MAX_NOTIONAL_LEVERAGE = 5.0                 # 标准档(2026-12-22回滚): 名义杠杆上限5x
# 永远保留的现金比例（占权益），新开仓不得动用，跌破则减仓恢复
CASH_RESERVE_PCT = 0.20                     # 标准档(2026-12-22回滚): 永远保留权益的20%现金
# 权益达到该值后永久切换到阶段 B：更低杠杆、更小风险预算、底线上移
PHASE_B_EQUITY = 20000.0
PHASE_B_LEVERAGE = 2.0
PHASE_B_RISK_PCT = 0.02
SIM_FLOOR_ENABLED = True                         # 模拟保本线总开关：True=棘轮保本线(30%容忍, 人工要求2026-12-22回滚风控恢复)
SIM_FLOOR_PCT = 0.30                             # 模拟保本线容忍比例：保本线=滚存本金×(1-该比例)，只升不降（人工批准2026-12-18：30%；2%会被单笔正常止损触线停摆）
GAP_DYNAMIC_GUARD = True                         # 动态缺口闸(人工批准2026-12-20)：缓冲>=最坏跌停缺口损失才许留隔夜，取代一刀切仅日内
STOP_COOLDOWN_DAYS = 3                           # 止损后冷却(训练结论2026-12-20)：立即再进场均-105.9 vs 首笔+84.6；冷却内仅回踩再入场源可进
FACTOR_SOURCE_ENABLED = True                      # 因子独立信号源(人工批准2026-12-22): OOS段9通过品种|pos|>=0.3 均+76.5 t2.03 频率2.4倍
FACTOR_ENTRY_THRESHOLD = 0.3                       # 因子入场阈值(tanh仓位绝对值)
PA_DECISION_MIN_CONF = 60                         # PA决策层最低置信(人工批准2026-12-22回升): 近周可交易PA信号置信中位62, 低于60仍走规则源兜底
PA_REVERSAL_ENABLED = True                        # PA反向反手(人工要求2026-12-22): 持仓遇PA高置信反向信号+过门槛→强制反手，经理不得用日线趋势压回
# 杠杆确定性梯子：本金低于该线一律无杠杆；≥该线+证据源+记分卡奖励+现金余量才到2倍（2026-12-18与LLM置信度解耦）
NO_LEV_BELOW_EQUITY = 10000.0
# 手数硬上限，实际手数由风险预算、杠杆和保证金共同决定
MAX_LOTS = 10
MAX_MARGIN_PER_LOT = 5000.0
# 止损距离按价格百分比计；期货带杠杆，止损必须收紧
STOP_DISTANCE_PCT = 0.02
# 摩擦感知门槛（锁定常量，不热改；改动以 git 提交为审计）：
# 1:1 盈亏比需 58-64% 胜率才保本，实测信号胜率仅 17-54%，故要求目标金额覆盖摩擦并留出盈亏比
MIN_REWARD_RISK = 1.5
MIN_TARGET_FRICTION_MULT = 3.0
# 入场精修（参考架构 B7，锁定常量）：止损按 15m ATR×1.5 缩放并受 STOP_DISTANCE_PCT 上限约束；
# 目标锚定方向侧 SR 结构位且盈亏比≥MIN_REWARD_RISK；限价/突破单成交前需 1m 触发确认
ENTRY_ATR_MULT = 1.5
ENTRY_ATR_N = 14
ENTRY_CONFIRM_PERIOD = "1"
# 日线尾巴信号源（离线实验 e≈0.25 跨种子稳定，人工批准采纳进模拟盘 2026-12-15）
VOL_BAND_LOW = 0.002        # ATR/价 下限：太死的水不做
VOL_BAND_HIGH = 0.012       # 上限：太疯的水不做
TAIL_EXIT_DAYS = 40         # 无目标尾巴单持有上限（日线根数），到点市价离场
# 单笔风险帽：模拟盘与实盘统一12%墙（2026-12-16 人工批准：2%帽在5000本金下数学保证零成交，
# "按兵不动就是最大的亏损"）。生存锁改由保本线停手+人工恢复承担，而非事先禁止交易。
PER_TRADE_RISK_CAP_PCT = 0.12               # 标准档(2026-12-22回滚): 单笔风险上限12%
LIVE_PER_TRADE_RISK_CAP_PCT = 0.12               # 标准档(2026-12-22回滚): 单笔风险上限12%
REENTRY_ENABLED = True      # 止损后趋势未坏+回踩MA20再入场（离线 e=0.281）
# 持仓管理（B8，锁定常量）：默认OFF，离线配对≥30对证明有效后人工 promote（单向）
POSITION_MGMT_ENABLED = True   # 盈利保护(人工要求2026-12-22): 浮盈≥1R后2×D1ATR追踪止损, 离线E5胜率29→38%且≤1万几何更高
TIME_EXIT_BARS = 0          # 0=暂停：日线信号与2h时间止损周期错配会砍赢家；待盘中信号源证明后启用8
TRAIL_TRIGGER_R = 1.0       # 浮盈达1×初始风险后启动移动止损
TRAIL_ATR_MULT = 2.0        # 追踪距离2×D1 ATR（E5实验最优；1.5或加保本底均更差）
# 最大滑点容忍跳数：超过即撤单重挂/放弃，防盘口深度不足吞噬本金
MAX_SLIPPAGE_TICKS = 2
# 实盘柜台→本地强制同步间隔秒数（一切以 CTP 柜台为准）
CTP_SYNC_INTERVAL = 10
# 单笔止损金额、单日亏损金额相对账户权益的上限
PER_TRADE_LOSS_CAP_PCT = 0.15
DAILY_LOSS_LIMIT_PCT = 0.10
PA_ANALYSIS_BARS = 100
PA_WORKERS = 4
# 盘中运行：只分析少数品种，用 15 分钟 K 线，间隔可调
INTRADAY_PA_SYMBOLS = 6                          # 时效加档(人工要求2026-12-22): 每轮分析4→6品种
INTRADAY_BARS = 60
INTRADAY_PERIOD = "15"
# rollout 路径数：盘中缩减省算力，夜间/收盘用全量深度推演
ROLLOUT_PATHS_INTRADAY = 300
ROLLOUT_PATHS_DAILY = 1000
SESSION_INTERVAL_MIN = 5                         # 时效加档(人工要求2026-12-22 PA快决策): 盘中周期10→5分钟
# 盘中快速触发：品种自上一轮价格急变超过该比例时，不等满10分钟即插队一轮
FAST_TRIGGER_PCT = 0.008
FAST_CHECK_SECONDS = 30
# 夜盘体验档（仅模拟盘）：夜盘限价单反抽距离>0.3%且信心>=40且风控允许时，改市价1手成交，
# 用于积累实时夜盘经验；实盘与并行实盘镜像不受此档影响。
NIGHT_EXPERIENCE_MODE = True
NIGHT_EXPERIENCE_MIN_CONF = 40
# 日预算已取消（2026-12-16 人工批准）：token 仍逐轮计入摩擦成本，节流只靠空仓无波动跳过+自适应间隔
GUARDIAN_POLL_SECONDS = 3
PENDING_TTL_MIN = 30
PENDING_ORDERS_PATH = STATE_DIR / "pending_orders.json"
ALPHA_TRAIN_STEPS = 150
ALPHA_BATCH_SIZE = 64
ALPHA_TRAIN_SYMBOLS = ("m", "ma", "ta")
DEEPSEEK_MODEL = "deepseek-flash"
# 本地小模型混合推理：llama.cpp server（OpenAI 兼容），配置内用途走本地，其余走 DeepSeek
LOCAL_LLM_ENABLED = os.environ.get("QUANT_LOCAL_LLM", "0") != "0"   # 本地4B退役(人工批准2026-12-19)：全走DeepSeek，token不省
LOCAL_LLM_PORT = int(os.environ.get("QUANT_LOCAL_LLM_PORT", "8080"))
LOCAL_LLM_PURPOSES = os.environ.get("QUANT_LOCAL_LLM_PURPOSES", "screen")
LOCAL_LLM_MODEL = os.environ.get("QUANT_LOCAL_LLM_MODEL", "qwen3-4b-local")
LOCAL_LLM_THREADS = int(os.environ.get("QUANT_LOCAL_LLM_THREADS", "8"))
LOCAL_LLM_CTX = int(os.environ.get("QUANT_LOCAL_LLM_CTX", "8192"))
# 预编译 llama-server（含 Vulkan/CPU 后端）；本机实测 RX550 上 Vulkan 比纯 CPU 更慢，故 -ngl 0
LOCAL_LLAMA_SERVER_EXE = os.environ.get("QUANT_LLAMA_SERVER_EXE", r"E:\llm\llamacpp-vulkan\llama-server.exe")
LOCAL_MODEL_PATH = os.environ.get("QUANT_LOCAL_MODEL_PATH", r"E:\llm\models\Qwen3-4B-Instruct-2507-Q4_K_M.gguf")


@dataclass(frozen=True)
class Variety:
    code: str
    name: str
    sina: str
    multiplier: float
    # 保证金率和手续费为近似值，会随交易所和期货公司调整
    margin_rate: float
    fee_per_lot: float
    price_tick: float


UNIVERSE: tuple[Variety, ...] = (
    Variety("c", "玉米", "C0", 10, 0.10, 1.2, 1),
    Variety("cs", "淀粉", "CS0", 10, 0.09, 1.5, 1),
    Variety("m", "豆粕", "M0", 10, 0.08, 1.5, 1),
    Variety("rm", "菜粕", "RM0", 10, 0.08, 1.5, 1),
    Variety("ma", "甲醇", "MA0", 10, 0.08, 3.2, 1),
    Variety("ta", "PTA", "TA0", 5, 0.07, 3.0, 2),
    Variety("fg", "玻璃", "FG0", 20, 0.09, 6.0, 1),
    Variety("sa", "纯碱", "SA0", 20, 0.09, 3.5, 1),
    Variety("ur", "尿素", "UR0", 20, 0.07, 5.0, 1),
    Variety("v", "PVC", "V0", 5, 0.08, 1.0, 1),
    Variety("rb", "螺纹钢", "RB0", 10, 0.08, 3.0, 1),
    Variety("sr", "白糖", "SR0", 10, 0.07, 3.0, 1),
)

# 按品种滑点容忍跳数（最小变动价位不同）：环境变量 QUANT_SLIPPAGE_TICKS_<code> 覆盖
SLIPPAGE_TICKS_BY_CODE = {v.code: int(os.environ.get(f"QUANT_SLIPPAGE_TICKS_{v.code}", str(MAX_SLIPPAGE_TICKS))) for v in UNIVERSE}
# 高波动状态过滤(人工批准2026-12-22 抬夏普): 截面平均ATR% > 近60日80分位时暂停新开仓(持仓照常)
VOL_REGIME_FILTER_ENABLED = True
VOL_REGIME_PCT = 80
VOL_REGIME_WINDOW = 60
