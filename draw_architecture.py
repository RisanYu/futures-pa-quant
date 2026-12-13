"""渲染当前工作流架构图（深色玻璃风，分组容器 + 彩色连线 + 避让标签 + 图例）。"""
from __future__ import annotations

import matplotlib
matplotlib.use("Agg")
import matplotlib.pyplot as plt
from matplotlib.patches import FancyBboxPatch, FancyArrowPatch, Rectangle
from matplotlib.font_manager import FontProperties

FONT = FontProperties(family="Microsoft YaHei")
FB = FontProperties(family="Microsoft YaHei", weight="bold")

BG = "#0a0e1a"
INK = "#e8ecf5"
MUT = "#97a0b5"
CYAN = "#22d3ee"
GREEN = "#34d399"
PURPLE = "#a78bfa"
GRAY = "#94a3b8"
AMBER = "#fbbf24"
OLIVE = "#8a8f3c"

W, H = 210, 64
COLS = {1: 170, 2: 430, 3: 690, 4: 950, 5: 1210, 6: 1460}
ROWS = {0: 120, 1: 230, 2: 340, 3: 450, 4: 560, 5: 670, 6: 780, 7: 890}

# key: (col, row, color, title, subtitle)
NODES = {
    "sina":     (1, 0, GRAY,  "新浪 / akshare", "期货日线·分钟·实时报价(主)"),
    "em":       (6, 0, GRAY,  "东财(备)", "交叉校验·限流冷却·不混拼"),
    "deepseek": (5, 0, GRAY,  "DeepSeek API", "deepseek-flash"),
    "sync":     (1, 1, GREEN, "run_data_sync", "回填+增量·心跳3次→DOWN"),
    "sources":  (2, 1, GREEN, "多源故障切换", "sina→local同源·缓存兜底"),
    "db":       (3, 1, PURPLE,"quant.db (SQLite)", "candles带src/decisions/fills/practice"),
    "load":     (1, 2, GREEN, "load_data", "库优先读K线+实时价"),
    "breaker":  (4, 2, AMBER, "熔断 CircuitBreaker", "失败/超时→wait 不卡死"),
    "paper":    (5, 2, GRAY,  "PaperBroker 模拟盘", "paper_account.json 持久化"),
    "ctp":      (6, 2, GRAY,  "CTP SimNow/实盘", "计划·开户报备后接入"),
    "sr":       (1, 3, CYAN,  "支撑/阻力 sr_scan", "价位概率"),
    "alpha":    (2, 3, CYAN,  "因子 alpha_signal", "仅确认·不生成候选"),
    "pa":       (3, 3, CYAN,  "PA_Agent 价格行为", "单图主决策·增量/复用"),
    "mem":      (4, 3, PURPLE,"pa_last / 交易记忆", "增量缓存·战绩回灌"),
    "pending":  (5, 3, PURPLE,"条件单 pending", "限价/突破·本地触发"),
    "guardian": (6, 3, GREEN, "run_guardian 风控", "无状态·独立·5s对账"),
    "executor": (5, 4, GREEN, "executor 执行保护", "在途锁·2跳滑点·ghost-safe"),
    "long":     (1, 4, GREEN, "做多筛选", "候选+路径规划"),
    "short":    (2, 4, GREEN, "做空筛选", "候选+路径规划"),
    "rollout":  (3, 4, GREEN, "统计 rollout", "1000路径·EV/胜率/建议"),
    "integrity":(4, 4, AMBER, "数据完整性闸门", "缺根/断流/混拼→halt·3连停手"),
    "portfolio":(2, 5, GREEN, "交易经理 portfolio", "候选取舍·halt保护"),
    "execute":  (3, 5, GREEN, "execute 风控下单", "时延/完整性·2跳滑点·防幽灵"),
    "dash":     (4, 5, CYAN,  "dashboard 3000/8443", "实时浮盈·K线·操作"),
    "health":   (5, 5, GREEN, "health_monitor", "进程/权益骤降/断流"),
    "qq":       (6, 5, GRAY,  "QQ 机器人", "每轮分析/风控/告警推送"),
    "review":   (4, 6, CYAN,  "复盘 review/热力图", "决策审计·MFE/MAE"),
    "watchdog": (5, 6, GREEN, "watchdog 看门狗", "缺什么起什么·自愈"),
    "harness":  (6, 6, GRAY,  "Harness 协同", "文件通路·意见回灌"),
    "weekly":   (4, 7, CYAN,  "weekly_report 周报", "资金曲线·回撤·滑点·延迟"),
    "practice": (1, 7, CYAN,  "夜间AI练习", "历史窗口离线重做决策"),
    "mine":     (2, 7, CYAN,  "nightly_mine 挖掘", "AlphaMaster RL 续训"),
    "validate": (3, 7, CYAN,  "validate_factors", "全样本+样本外双门槛"),
}

GROUPS = [
    (40, 176, 520, 108, "采集容器（多源·心跳·同源链）"),
    (40, 288, 780, 434, "决策工作流 LangGraph（盘中每10分钟 / 收盘日线）"),
    (820, 288, 260, 214, "熔断与记忆"),
    (1080, 288, 510, 324, "执行与账户（无状态·柜台为准）"),
    (820, 618, 770, 324, "监控 · 复盘 · 推送 · 自愈 · 周报"),
    (40, 838, 780, 104, "夜间自我进化（收盘后·CPU闲置）"),
]

# src, dst, label, color, dashed, rad
EDGES = [
    ("sina", "sync", "历史/实时", GREEN, False, 0.0),
    ("sina", "sources", "主", GREEN, False, 0.1),
    ("em", "sources", "备·校验", GRAY, True, 0.2),
    ("sources", "sync", "同源链", GREEN, False, 0.0),
    ("sources", "load", "兜底/缓存", GREEN, True, 0.2),
    ("sync", "db", "upsert带src", PURPLE, False, 0.15),
    ("db", "load", "读K线", PURPLE, False, 0.15),
    ("load", "sr", "", CYAN, False, 0.0),
    ("load", "alpha", "", CYAN, False, 0.1),
    ("load", "pa", "K线快照", CYAN, False, 0.12),
    ("deepseek", "breaker", "LLM", GRAY, False, 0.1),
    ("breaker", "pa", "熔断wait", AMBER, True, 0.1),
    ("breaker", "portfolio", "熔断halt", AMBER, True, 0.2),
    ("breaker", "practice", "熔断", AMBER, True, 0.25),
    ("pa", "mem", "增量缓存", PURPLE, False, 0.0),
    ("mem", "pa", "复用", PURPLE, True, 0.2),
    ("pa", "long", "PA信号", GREEN, False, 0.12),
    ("pa", "short", "PA信号", GREEN, False, 0.1),
    ("sr", "long", "价位", CYAN, False, 0.0),
    ("alpha", "short", "因子确认", CYAN, False, 0.0),
    ("rollout", "long", "路径规划", GREEN, False, -0.3),
    ("rollout", "short", "路径规划", GREEN, False, -0.2),
    ("long", "portfolio", "候选", GREEN, False, 0.1),
    ("short", "portfolio", "候选", GREEN, False, 0.0),
    ("portfolio", "execute", "plan/halt", GREEN, False, 0.0),
    ("execute", "paper", "模拟下单", GREEN, False, 0.15),
    ("execute", "executor", "实盘路径", GREEN, False, 0.1),
    ("executor", "ctp", "报单+在途锁", GREEN, False, 0.15),
    ("guardian", "paper", "强制同步10s", PURPLE, True, 0.2),
    ("execute", "db", "决策/成交", PURPLE, False, 0.3),
    ("execute", "pending", "挂条件单", PURPLE, False, 0.2),
    ("paper", "guardian", "持仓持久化", PURPLE, False, 0.15),
    ("guardian", "paper", "止损止盈", GREEN, False, 0.2),
    ("pending", "guardian", "触发", PURPLE, False, 0.0),
    ("paper", "ctp", "将来切换", GRAY, True, 0.0),
    ("db", "review", "复盘/热力图", PURPLE, False, 0.3),
    ("practice", "db", "练习记录", PURPLE, False, 0.3),
    ("practice", "mine", "接续", CYAN, False, 0.0),
    ("mine", "validate", "回测", CYAN, False, 0.0),
    ("validate", "alpha", "采用门槛", CYAN, True, 0.3),
    ("paper", "dash", "权益/持仓", CYAN, False, 0.15),
    ("guardian", "qq", "风控推送", GRAY, False, 0.15),
    ("execute", "qq", "每轮分析", GRAY, False, 0.2),
    ("health", "qq", "告警", GRAY, False, 0.0),
    ("watchdog", "health", "拉起", GREEN, True, 0.0),
    ("watchdog", "guardian", "拉起", GREEN, True, 0.2),
    ("watchdog", "sync", "拉起", GREEN, True, 0.3),
    ("qq", "harness", "协同文件", GRAY, True, 0.0),
    ("harness", "portfolio", "意见回灌", GRAY, True, 0.3),
    ("db", "integrity", "校验K线", PURPLE, False, 0.2),
    ("integrity", "execute", "halt/放行", AMBER, False, 0.1),
    ("integrity", "health", "停手告警", GREEN, False, 0.1),
    ("execute", "qq", "黑匣子成交", GRAY, False, -0.2),
    ("guardian", "ctp", "定时对账5s", GRAY, True, 0.0),
    ("db", "weekly", "周报数据", PURPLE, False, 0.35),
    ("weekly", "qq", "周报推送", GRAY, False, 0.2),
]


def rect(key):
    c, r, *_ = NODES[key]
    cx, cy = COLS[c], ROWS[r]
    return (cx - W / 2, cy - H / 2, cx + W / 2, cy + H / 2)


def center(key):
    c, r, *_ = NODES[key]
    return (COLS[c], ROWS[r])


def overlaps(box, boxes):
    x0, y0, x1, y1 = box
    for a0, b0, a1, b1 in boxes:
        if x0 < a1 and a0 < x1 and y0 < b1 and b0 < y1:
            return True
    return False


def main():
    fig, ax = plt.subplots(figsize=(16, 10), dpi=150)
    fig.patch.set_facecolor(BG)
    ax.set_facecolor(BG)
    ax.set_xlim(0, 1600)
    ax.set_ylim(1000, 0)
    ax.axis("off")

    for x, y, w, h, label in GROUPS:
        ax.add_patch(Rectangle((x, y), w, h, fill=False, edgecolor=OLIVE, lw=1.2, alpha=0.8, zorder=1))
        ax.text(x + 10, y + 13, label, color=OLIVE, fontproperties=FB, fontsize=9, va="center", zorder=2)

    node_boxes = [rect(k) for k in NODES]
    for key, (c, r, color, title, sub) in NODES.items():
        x, y = COLS[c] - W / 2, ROWS[r] - H / 2
        ax.add_patch(FancyBboxPatch((x, y), W, H, boxstyle="round,pad=0,rounding_size=10",
                                    facecolor="#12172b", edgecolor=color, lw=1.6, zorder=3))
        ax.text(COLS[c], ROWS[r] - 9, title, color=INK, fontproperties=FB, fontsize=10.5, ha="center", va="center", zorder=4)
        ax.text(COLS[c], ROWS[r] + 13, sub, color=MUT, fontproperties=FONT, fontsize=8, ha="center", va="center", zorder=4)

    placed = []
    for src, dst, label, color, dashed, rad in EDGES:
        a, b = center(src), center(dst)
        ax.add_patch(FancyArrowPatch(a, b, connectionstyle=f"arc3,rad={rad}",
                                     arrowstyle="-|>", mutation_scale=12, color=color, lw=1.3, alpha=0.85,
                                     linestyle="--" if dashed else "-", zorder=2, shrinkA=34, shrinkB=34))
        if not label:
            continue
        pw, ph = len(label) * 8 + 12, 16
        spot = None
        for t in (0.5, 0.35, 0.65, 0.25, 0.75):
            mx, my = a[0] + (b[0] - a[0]) * t, a[1] + (b[1] - a[1]) * t
            box = (mx - pw / 2, my - ph / 2, mx + pw / 2, my + ph / 2)
            if not overlaps(box, node_boxes) and not overlaps(box, placed):
                spot = (mx, my, box)
                break
        if spot:
            mx, my, box = spot
            placed.append(box)
            ax.text(mx, my, label, color=color, fontproperties=FONT, fontsize=7.5, ha="center", va="center",
                    bbox=dict(boxstyle="round,pad=0.25", facecolor=BG, edgecolor=color, lw=0.6, alpha=0.95), zorder=5)

    ax.text(40, 26, "期货智能体工作流 · 当前架构与数据流", color=INK, fontproperties=FB, fontsize=17, va="center")
    ax.text(40, 52, "PA 单图主决策 · rollout · 熔断 · 多源同源链+心跳 · 完整性/混拼闸门 · 在途锁+2跳滑点 · 柜台10s强制同步 · 黑匣子 · 模拟盘→CTP",
            color=MUT, fontproperties=FONT, fontsize=9.5, va="center")

    legend = [("分析/前端", CYAN), ("后端/执行", GREEN), ("数据库/存储", PURPLE), ("外部系统", GRAY), ("风控/熔断", AMBER)]
    lx = 40
    for label, color in legend:
        ax.add_patch(FancyBboxPatch((lx, 962), 16, 12, boxstyle="round,pad=0,rounding_size=3",
                                    facecolor="none", edgecolor=color, lw=1.6))
        ax.text(lx + 24, 968, label, color=MUT, fontproperties=FONT, fontsize=9, va="center")
        lx += 130
    ax.text(lx + 20, 968, "虚线 = 计划/控制/回灌", color=MUT, fontproperties=FONT, fontsize=9, va="center")

    out = "docs/architecture.svg"
    fig.savefig(out, facecolor=BG, bbox_inches="tight", pad_inches=0.15)
    print("saved", out)


if __name__ == "__main__":
    main()