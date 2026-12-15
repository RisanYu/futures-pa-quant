"""渲染工作流架构图：参考深色分带风格，固定槽位+正交连线，反馈线走外侧专用通道避免交叉。

纯 SVG 手写坐标（不依赖 matplotlib），输出 docs/architecture.svg。
用法：python draw_architecture.py
"""
from __future__ import annotations

from pathlib import Path

ROOT = Path(__file__).resolve().parent
OUT = ROOT / "docs" / "architecture.svg"

BG = "#070b14"
BAND = "#0d1220"
BAND_EDGE = "#232c44"
INK = "#e8ecf5"
MUT = "#97a0b5"
LABEL = "#cbd5e1"
LINE = "#5b6b8c"
GREEN = ("#22c55e", "#0c1f16")
RED = ("#f43f5e", "#260d15")
PURPLE = ("#8b5cf6", "#150f2b")
GRAY = ("#64748b", "#10141f")

W, H = 1240, 1580
COL = {"A": 250, "B": 620, "C": 990}
BW, BH = 300, 78
BAND_H, GAP, Y0 = 140, 16, 90
GUT_L, GUT_R = 62, 1180

parts: list[str] = []


def esc(s: str) -> str:
    return s.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")


def band(i: int, title: str) -> int:
    y = Y0 + (i - 1) * (BAND_H + GAP)
    parts.append(f'<rect x="40" y="{y}" width="{W - 80}" height="{BAND_H}" rx="14" fill="{BAND}" stroke="{BAND_EDGE}"/>')
    parts.append(f'<text x="60" y="{y + 26}" font-size="13" font-weight="bold" fill="{LABEL}">{i:02d} / {esc(title)}</text>')
    return y


def box(col: str, y: int, title: str, sub: str, color=GREEN) -> tuple[int, int]:
    edge, fill = color
    x = COL[col] - BW // 2
    by = y + 44
    parts.append(f'<rect x="{x}" y="{by}" width="{BW}" height="{BH}" rx="10" fill="{fill}" stroke="{edge}" stroke-width="1.4"/>')
    parts.append(f'<text x="{COL[col]}" y="{by + 30}" font-size="14" font-weight="bold" fill="{INK}" text-anchor="middle">{esc(title)}</text>')
    parts.append(f'<text x="{COL[col]}" y="{by + 54}" font-size="11" fill="{MUT}" text-anchor="middle">{esc(sub)}</text>')
    return COL[col], by


def varrow(x: int, y1: int, y2: int, dashed=False, label=""):
    d = ' stroke-dasharray="5 4"' if dashed else ""
    parts.append(f'<path d="M {x} {y1} L {x} {y2 - 7}" fill="none" stroke="{LINE}" stroke-width="1.3"{d} marker-end="url(#ar)"/>')
    if label:
        parts.append(f'<text x="{x + 8}" y="{(y1 + y2) // 2}" font-size="10" fill="{MUT}">{esc(label)}</text>')


def harrow(y: int, x1: int, x2: int, dashed=False, label=""):
    d = ' stroke-dasharray="5 4"' if dashed else ""
    sx = x1 + (BW // 2 if x2 > x1 else -BW // 2)
    ex = x2 - (BW // 2 + 7 if x2 > x1 else -(BW // 2 + 7))
    parts.append(f'<path d="M {sx} {y} L {ex} {y}" fill="none" stroke="{LINE}" stroke-width="1.3"{d} marker-end="url(#ar)"/>')
    if label:
        parts.append(f'<text x="{(sx + ex) // 2}" y="{y - 6}" font-size="10" fill="{MUT}" text-anchor="middle">{esc(label)}</text>')


def elbow(points: list[tuple[int, int]], dashed=False, label=""):
    d = ' stroke-dasharray="5 4"' if dashed else ""
    path = "M " + " L ".join(f"{x} {y}" for x, y in points)
    parts.append(f'<path d="{path}" fill="none" stroke="{LINE}" stroke-width="1.3"{d} marker-end="url(#ar)"/>')
    if label:
        mx, my = points[len(points) // 2]
        parts.append(f'<text x="{mx + 6}" y="{my}" font-size="10" fill="{MUT}">{esc(label)}</text>')


def main() -> None:
    parts.append(f'<svg xmlns="http://www.w3.org/2000/svg" width="{W}" height="{H}" viewBox="0 0 {W} {H}" font-family="Microsoft YaHei, PingFang SC, sans-serif">')
    parts.append(f'<rect width="{W}" height="{H}" fill="{BG}"/>')
    parts.append('<defs><marker id="ar" viewBox="0 0 10 10" refX="9" refY="5" markerWidth="7" markerHeight="7" orient="auto-start-reverse"><path d="M 0 0 L 10 5 L 0 10 z" fill="#5b6b8c"/></marker></defs>')
    parts.append(f'<circle cx="52" cy="40" r="5" fill="#22d3ee"/>')
    parts.append(f'<text x="68" y="46" font-size="19" font-weight="bold" fill="{INK}">期货 PA 量化工作流：数据 → 结构 → 信号(角色锁) → 精修 → 经理 → 执行/守护 → 复盘证据</text>')
    parts.append(f'<text x="68" y="70" font-size="12" fill="{MUT}">模拟盘优先 · 单向安全锁 · 摩擦/盈亏比硬门槛 · 证据未证明前低频保护</text>')

    y1 = band(1, "数据采集与同步")
    a1 = box("A", y1, "多源行情采集", "新浪主 / 东财校验 · 心跳 · 完整性分级", GRAY)
    b1 = box("B", y1, "中央 SQLite K线库", "D1 / 15m / 1m · 同源累积兜底")
    harrow(a1[1] + BH // 2, a1[0], b1[0])

    y2 = band(2, "结构扫描")
    b2 = box("B", y2, "SR 结构位", "日线 + 15m · 支撑 / 阻力 / 结构目标")
    varrow(b1[0], y1 + 44 + BH, y2 + 44)

    y3 = band(3, "信号与角色锁")
    a3 = box("A", y3, "本地 4B 紧凑 PA", "screen / 夜间对照 · 免费 · ~3k token")
    b3 = box("B", y3, "规则基线 + rollout EV 闸门", "候选唯一来源 · 消融单向锁")
    c3 = box("C", y3, "LLM / PA = 解释层", "edge≤0 自动降级 · 回升人工 promote", RED)
    varrow(b2[0], y2 + 44 + BH, y3 + 44)
    harrow(a3[1] + BH // 2, a3[0], b3[0], label="对照")
    harrow(c3[1] + BH // 2, c3[0], b3[0], dashed=True, label="解释附件")

    y4 = band(4, "入场精修 B7")
    b4 = box("B", y4, "ATR×1.5 止损 + 结构目标", "盈亏比≥1.5 · 目标≥3×摩擦 · 1m 触发确认")
    varrow(b3[0], y3 + 44 + BH, y4 + 44)

    y5 = band(5, "交易经理")
    b5 = box("B", y5, "DeepSeek 经理", "targets / pending · 门槛硬校验 · 杠杆自选 · 记分卡")
    varrow(b4[0], y4 + 44 + BH, y5 + 44)

    y6 = band(6, "执行与守护")
    b6 = box("B", y6, "executor", "滑点容忍 · 在途锁 · ghost-safe · 柜台同步")
    c6 = box("C", y6, "guardian", "止损止盈 · 条件单TTL · 隔夜保护 · B8 OFF")
    varrow(b5[0], y5 + 44 + BH, y6 + 44)
    harrow(b6[1] + BH // 2, b6[0], c6[0])

    y7 = band(7, "风控墙")
    c7 = box("C", y7, "风控墙", "保本4900 · 20%现金 · 日预算 · 杠杆上限", RED)
    varrow(c6[0], y6 + 44 + BH, y7 + 44)
    elbow([(c7[0] + BW // 2, c7[1] + BH // 2), (1160, c7[1] + BH // 2), (1160, c6[1] + BH // 2), (c6[0] + BW // 2 + 7, c6[1] + BH // 2)], label="拒绝 / 减仓")

    y8 = band(8, "复盘与证据")
    a8 = box("A", y8, "review 真实成交同源", "复盘页 · 热力图 · 反事实标注", PURPLE)
    b8 = box("B", y8, "证据与自改进", "ablation配对 · 四门槛 · audit · self_improve", PURPLE)
    varrow(b6[0], y6 + 44 + BH, y8 + 44, label="成交流水")
    harrow(b8[1] + BH // 2, b8[0], a8[0])
    elbow([(b8[0] + BW // 2, b8[1] + BH // 2), (1185, b8[1] + BH // 2), (1185, c3[1] + BH // 2), (c3[0] + BW // 2 + 7, c3[1] + BH // 2)], dashed=True, label="角色降级 / 审计")

    y9 = band(9, "推送与监控")
    b9 = box("B", y9, "QQ 黑匣子 + 监控", "health 自愈 · watchdog · dashboard 终端风")
    varrow(b8[0], y8 + 44 + BH, y9 + 44)

    ly = H - 46
    parts.append(f'<text x="60" y="{ly}" font-size="12" font-weight="bold" fill="{LABEL}">图例</text>')
    lx = 110
    for color, name in ((GREEN, "逻辑 / agent"), (RED, "闸门 / 风控"), (PURPLE, "持久化 / 证据"), (GRAY, "外部源")):
        parts.append(f'<rect x="{lx}" y="{ly - 12}" width="16" height="12" rx="3" fill="{color[1]}" stroke="{color[0]}"/>')
        parts.append(f'<text x="{lx + 22}" y="{ly - 2}" font-size="11" fill="{MUT}">{name}</text>')
        lx += 150
    parts.append(f'<path d="M {lx} {ly - 6} L {lx + 30} {ly - 6}" stroke="{LINE}" stroke-width="1.3" stroke-dasharray="5 4"/>')
    parts.append(f'<text x="{lx + 36}" y="{ly - 2}" font-size="11" fill="{MUT}">解释 / 降级反馈</text>')
    parts.append("</svg>")
    OUT.parent.mkdir(parents=True, exist_ok=True)
    OUT.write_text("\n".join(parts), encoding="utf-8")
    print(f"written {OUT} ({OUT.stat().st_size} bytes)")


if __name__ == "__main__":
    main()