"""LangGraph 工作流的各个节点。"""
from __future__ import annotations

import json
import subprocess
from datetime import datetime, time as clock, timedelta
from typing import TypedDict

import pandas as pd

from . import market_data as md, memory, notify, pa_bridge, store, entry_plan
from . import contracts as _contracts
from .rollout import RolloutParams, rollout_symbol
from .broker import account_lock
from .llm import build_llm, build_local_llm, local_available
from .risk import (
    action_label as _action_label,
    daily_principal,
    enforce_caps,
    floor_equity,
    leverage_cap,
    make_broker as _broker,
    notional_value,
    phase,
    position_limits,
    rejection_reason as _rejection_reason,
    risk_budget,
    roll_principal,
    signed_lots as _signed_lots,
    stop_and_target as _stop_and_target,
)
from .settings import (
    ALPHA_BATCH_SIZE,
    ALPHA_REPO,
    ALPHA_TRAIN_STEPS,
    ALPHA_TRAIN_SYMBOLS,
    ALPHA_WORK_DIR,
    CASH_RESERVE_PCT,
    DATA_DIR,
    DAILY_LOSS_LIMIT_PCT,
    INITIAL_CASH,
    INTRADAY_BARS,
    INTRADAY_PA_SYMBOLS,
    INTRADAY_PERIOD,
    MAX_LOTS,
    NO_LEV_BELOW_EQUITY,
    MAX_NOTIONAL_LEVERAGE,
    MIN_REWARD_RISK,
    MIN_TARGET_FRICTION_MULT,
    PAPER_ACCOUNT_PATH,
    PENDING_ORDERS_PATH,
    PENDING_TTL_MIN,
    PYTHON,
    ROLLOUT_PATHS_DAILY,
    ROLLOUT_PATHS_INTRADAY,
    ROOT,
    SR_REPO,
    STATE_DIR,
    STOP_DISTANCE_PCT,
    TAIL_EXIT_DAYS,
    TIMEFRAME,
    UNIVERSE,
)

NAMES = {v.code: v.name for v in UNIVERSE}
CODES = {v.name: v.code for v in UNIVERSE}
BY_CODE = {v.code: v for v in UNIVERSE}
ALPHA_WORKER = ROOT / "workflow" / "alpha_worker.py"
ORDER_TYPES = ("限价单", "突破单", "市价单")
FACTOR_MIN_STRENGTH = 0.3


class WorkflowState(TypedDict, total=False):
    date: str
    open_fast: bool
    prices: dict[str, float]
    close_prices: dict[str, float]
    price_source: str
    pa_mode: str
    levels: dict
    levels_intraday: dict
    signals: dict
    pa_decisions: dict
    long_candidates: list
    short_candidates: list
    plan: dict
    orders: list
    account: dict


def _read(code: str) -> pd.DataFrame:
    return pd.read_parquet(md.parquet_path(DATA_DIR, BY_CODE[code]))


def load_data(state: WorkflowState) -> dict:
    frames = md.update_all(DATA_DIR, UNIVERSE)
    closes = {code: float(df["close"].iloc[-1]) for code, df in frames.items()}
    from . import sources

    live, qsrc = sources.fetch_quotes_chain(list(NAMES))
    dates = [datetime.fromtimestamp(int(df["time"].iloc[-1])).strftime("%Y-%m-%d") for df in frames.values()]
    from . import integrity

    level, issues = integrity.gate()
    return {
        "date": max(dates) if dates else datetime.now().strftime("%Y-%m-%d"),
        "prices": {**closes, **live},
        "close_prices": closes,
        "price_source": f"实时行情({qsrc})" if live else "日线收盘价",
        "quote_source": qsrc,
        "integrity_ok": level != integrity.LEVEL_STOP,
        "integrity_level": level,
        "integrity_issues": issues,
    }


def sr_scan(state: WorkflowState) -> dict:
    import sys

    if str(SR_REPO) not in sys.path:
        sys.path.insert(0, str(SR_REPO))
    try:
        from src.local_data_loader import load_kline
        from src.sr_engine import SREngine
    except Exception as exc:  # noqa: BLE001
        # 支撑阻力(SR)外部仓库未随库分发（同 AlphaMaster）：缺失时降级为空结构位，不阻塞其余流程
        print(f"[WARN] 支撑阻力模块不可用（缺少外部仓库 {SR_REPO}）：{type(exc).__name__}: {exc}；本轮结构位为空", flush=True)
        return {"levels": {}, "levels_intraday": {}}

    engine = SREngine(n_zones=6)

    def compact(zone: dict) -> dict:
        return {
            "price": zone["center"],
            "distance_pct": zone["distance_pct"],
            "p_effective": zone["p_effective"],
            "bucket": zone["bucket"],
        }

    def summarize(zones, info) -> dict:
        supports = sorted((z for z in zones if z["zone_type"] == "support"), key=lambda z: -z["center"])
        resistances = sorted((z for z in zones if z["zone_type"] == "resistance"), key=lambda z: z["center"])
        return {
            "atr_pct": info.get("atr_pct"),
            "supports": [compact(z) for z in supports[:2]],
            "resistances": [compact(z) for z in resistances[:2]],
        }

    levels: dict = {}
    levels_intraday: dict = {}
    for code in NAMES:
        try:
            zones, info = engine.detect(load_kline(str(DATA_DIR), code, TIMEFRAME), code)
            levels[code] = summarize(zones, info)
        except Exception as exc:  # noqa: BLE001
            levels[code] = {"error": f"{type(exc).__name__}: {exc}"}
        # 盘中结构位用 15m（参考架构 B2 为 M15）：日线位对盘中太远，目标在评估窗口内不可达
        df = store.load_candles(code, INTRADAY_PERIOD)
        if df is not None and len(df) >= 60:
            try:
                zones, info = engine.detect(df.rename(columns={"tick_volume": "volume"}), code)
                levels_intraday[code] = summarize(zones, info)
            except Exception as exc:  # noqa: BLE001
                print(f"[WARN] {code} 15m结构位检测失败：{type(exc).__name__}: {exc}", flush=True)
    return {"levels": levels, "levels_intraday": levels_intraday}


def _valid_strategy(path) -> bool:
    if not path.exists():
        return False
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return False
    return bool(data.get("formula")) and float(data.get("best_score") or 0) > 0


def _run_alpha(args: list[str]) -> dict:
    process = subprocess.run(
        [PYTHON, "-X", "utf8", str(ALPHA_WORKER), "--repo", str(ALPHA_REPO), *args],
        cwd=ALPHA_WORK_DIR,
        capture_output=True,
        text=True,
        encoding="utf-8",
        timeout=3600,
    )
    for line in reversed(process.stdout.splitlines()):
        if line.startswith("__RESULT__"):
            return json.loads(line[len("__RESULT__"):])
    raise RuntimeError(f"AlphaMaster 子进程失败（退出码 {process.returncode}）: {process.stderr[-300:]}")


def make_alpha_node(train_steps: int | None):
    def alpha_signal(state: WorkflowState) -> dict:
        ALPHA_WORK_DIR.mkdir(parents=True, exist_ok=True)
        signals: dict = {}
        for code in NAMES:
            strategy = ALPHA_WORK_DIR / "strategies" / f"best_{code}.json"
            data_file = str(md.parquet_path(DATA_DIR, BY_CODE[code]))
            try:
                should_train = train_steps is not None or (
                    not _valid_strategy(strategy) and code in ALPHA_TRAIN_SYMBOLS
                )
                if should_train:
                    args = ["train", "--data-file", data_file, "--steps", str(train_steps or ALPHA_TRAIN_STEPS), "--batch", str(ALPHA_BATCH_SIZE)]
                    _run_alpha(args + (["--from-scratch"] if train_steps is not None else []))
                if not _valid_strategy(strategy):
                    signals[code] = {"state": "no_model"}
                    continue
                metrics_path = ALPHA_WORK_DIR / f"metrics_{code}.json"
                try:
                    metrics = json.loads(metrics_path.read_text(encoding="utf-8"))
                except (OSError, json.JSONDecodeError):
                    metrics = None
                if metrics is None:
                    signals[code] = {"state": "unvalidated", "message": "尚未回测检验"}
                    continue
                if not metrics.get("passed"):
                    signals[code] = {"state": "backtest_failed", **metrics}
                    continue
                info = json.loads(strategy.read_text(encoding="utf-8"))
                result = _run_alpha(["signal", "--data-file", data_file, "--strategy", str(strategy)])
                result["best_score"] = info.get("best_score")
                result["decoded"] = info.get("formula_decoded")
                signals[code] = result
            except Exception as exc:  # noqa: BLE001
                signals[code] = {"state": "error", "message": f"{type(exc).__name__}: {exc}"}
        return {"signals": signals}

    return alpha_signal




def _pa_overrides(pa: dict, role: str) -> dict | None:
    """PA决策层判定(人工批准2026-12-22回升): 非解释层+可交易方向+置信≥阈值→PA优先出候选。"""
    from .settings import PA_DECISION_MIN_CONF

    pa_dir = pa.get("direction")
    if (role != "explanation" and not pa.get("error") and pa_dir in ("long", "short")
            and pa.get("order_type") in ORDER_TYPES and float(pa.get("trade_confidence") or 0) >= PA_DECISION_MIN_CONF):
        return {"direction": pa_dir, "order_type": pa["order_type"], "stop": pa.get("stop_loss"),
                "target": pa.get("take_profit"),
                "reason": f"PA决策(置信{pa.get('trade_confidence')}):{(pa.get('reasoning') or '')[:80]}"}
    return None


def _pa_flip(state: dict, code: str, current: int, vol_ok: bool, halt: bool, price: float) -> dict | None:
    """PA反向反手判定(人工要求2026-12-22): 持仓遇PA高置信反向候选(过全部门槛)→反手目标，不等经理。"""
    if current == 0 or not vol_ok or halt:
        return None
    from .settings import PA_DECISION_MIN_CONF, PA_REVERSAL_ENABLED

    if not PA_REVERSAL_ENABLED:
        return None
    opp_sign = 1 if current < 0 else -1
    pool = state.get("long_candidates" if opp_sign > 0 else "short_candidates") or []
    for fc in pool:
        if (CODES.get(fc.get("品种")) == code and fc.get("信号源") == "pa"
                and float(fc.get("分析师交易信心") or 0) >= PA_DECISION_MIN_CONF
                and (fc.get("风控可开手数") or 0) >= 1 and fc.get("摩擦门槛") == "通过"
                and not (isinstance(fc.get("入场精修"), dict) and fc["入场精修"].get("拒绝"))):
            fstop = fc.get("分析师止损价")
            if fstop is not None and opp_sign * (price - float(fstop)) <= 0:
                fstop = None
            return {"code": code, "lots": opp_sign, "stop_loss": fstop, "take_profit": fc.get("分析师止盈价"), "leverage": 1,
                    "reason": f"PA反向反手(置信{fc.get('分析师交易信心')}):{(fc.get('分析师理由') or '')[:60]}"}
    return None

def _factor_decision(code: str, signals: dict) -> dict | None:
    """因子独立信号源(人工批准2026-12-22): 仅OOS通过的品种、|pos|>=阈值，方向=因子方向，无目标尾巴式出场。"""
    from .settings import FACTOR_ENTRY_THRESHOLD, FACTOR_SOURCE_ENABLED

    if not FACTOR_SOURCE_ENABLED:
        return None
    sig = (signals or {}).get(code) or {}
    if sig.get("state") != "ok":
        return None
    pos = sig.get("position")
    if pos is None or abs(float(pos)) < FACTOR_ENTRY_THRESHOLD:
        return None
    try:
        metrics = json.loads((ALPHA_WORK_DIR / f"metrics_{code}.json").read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return None
    if not metrics.get("passed"):
        return None
    return {"direction": "long" if float(pos) > 0 else "short", "order_type": "市价单", "stop": None, "target": None,
            "reason": f"因子独立源pos={float(pos):+.2f}(OOS通过)"}

def _intraday_codes(state: WorkflowState, cap: int) -> list[str]:
    """盘中优先分析有持仓、当前额度开得起、以及因子信号最强的品种。"""
    broker = _broker()
    prices = state["prices"]
    equity = broker.equity(prices)
    picked = [pos.symbol for pos in broker.positions]
    signals = state.get("signals", {})

    def today_open(code: str) -> float:
        df = store.load_candles(code, INTRADAY_PERIOD)
        if df is None or df.empty:
            return 0.0
        today = datetime.now().strftime("%Y-%m-%d")
        t = df[df["time"].map(lambda x: datetime.fromtimestamp(int(x)).strftime("%Y-%m-%d") == today)]
        return float(t["open"].iloc[0]) if len(t) else 0.0

    def mover(code: str) -> float:
        o = today_open(code)
        return abs(prices.get(code, 0) / o - 1) if o else 0.0

    from . import scorecard as _sc

    def rank(code: str) -> tuple:
        return (_sc.suspended(code) or _sc.symbol_points(code) <= _sc.PENALTY_POINTS, -abs(mover(code)))

    movers = sorted(NAMES, key=rank)
    picked += [c for c in movers[:cap] if c not in picked]

    def strength(code: str) -> float:
        signal = signals.get(code, {})
        return abs(float(signal.get("position") or 0)) if signal.get("state") == "ok" else 0.0

    affordable = [
        code
        for code in NAMES
        if position_limits(broker, code, prices[code], prices[code] * (1 - STOP_DISTANCE_PCT), equity, prices)["max_lots"] >= 1
    ]
    picked += [code for code in sorted(affordable, key=strength, reverse=True) if code not in picked]
    picked += [code for code in sorted(NAMES, key=strength, reverse=True) if code not in picked]
    try:
        previous = json.loads((STATE_DIR / "last_run.json").read_text(encoding="utf-8"))
        picked += [t["code"] for t in previous.get("plan", {}).get("targets", []) if t["code"] not in picked]
    except (OSError, json.JSONDecodeError, KeyError, TypeError):
        pass
    return picked[:cap]


def make_pa_node(intraday: bool = False, max_symbols: int | None = None):
    def pa_analysis(state: WorkflowState) -> dict:
        codes = _intraday_codes(state, max_symbols or INTRADAY_PA_SYMBOLS) if intraday else list(NAMES)
        mode = f"盘中{INTRADAY_PERIOD}分钟" if intraday else "收盘日线"
        if state.get("open_fast"):
            # 开盘快速通道：跳过PA LLM，候选仍由规则信号源产生，闸门不变
            return {
                "pa_decisions": {c: pa_bridge._wait_decision(c, NAMES[c], "开盘快速通道：跳过PA LLM，候选由规则信号源产生").to_dict() for c in codes},
                "pa_mode": mode,
            }
        if not state.get("integrity_ok", True):
            reason = "数据完整性校验未过：" + "；".join(state.get("integrity_issues") or [])[:120]
            return {
                "pa_decisions": {c: pa_bridge._wait_decision(c, NAMES[c], reason).to_dict() for c in codes},
                "pa_mode": mode,
            }
        frames = {}
        for code in codes:
            if intraday:
                try:
                    # 硬条件：仅收盘确认的K线进 PA/筛选；盘中形成中的bar只展示
                    frames[code] = md.closed_intraday(BY_CODE[code], INTRADAY_PERIOD)
                except Exception:  # noqa: BLE001
                    frames[code] = _read(code)
            else:
                frames[code] = _read(code)
        # 解释层不需要18万token全量PA：紧凑路径(~3k)足够，本地免费优先
        from . import ablation

        compact = ablation.effective_role() == "explanation"
        # 盘中要延迟：紧凑DeepSeek(~3k token, 秒级)；收盘后延迟无关：本地免费
        llm = build_local_llm() if compact and not intraday and local_available() else build_llm("intraday" if intraday else "daily")
        decisions = pa_bridge.analyze_many(
            llm,
            frames,
            {code: NAMES[code] for code in codes},
            timeframe=f"{INTRADAY_PERIOD}m" if intraday else "1d",
            bars_n=INTRADAY_BARS if intraday else None,
            intraday=intraday,
            compact=compact,
        )
        return {
            "pa_decisions": {code: decision.to_dict() for code, decision in decisions.items()},
            "pa_mode": mode,
        }

    return pa_analysis


def _daily_structure(code: str, price: float) -> dict:
    """高周期（日线）结构：均线位置、20 日区间位置、趋势判定。"""
    df = _read(code)
    close = df["close"]
    ma20 = float(close.rolling(20).mean().iloc[-1]) if len(close) >= 20 else None
    ma60 = float(close.rolling(60).mean().iloc[-1]) if len(close) >= 60 else None
    hi20 = float(df["high"].tail(20).max())
    lo20 = float(df["low"].tail(20).min())
    pos = round((price - lo20) / (hi20 - lo20) * 100, 1) if hi20 > lo20 else None
    trend = "震荡"
    if ma20 and ma60:
        if price > ma20 > ma60:
            trend = "多头排列"
        elif price < ma20 < ma60:
            trend = "空头排列"
        elif price > ma20:
            trend = "偏强"
        else:
            trend = "偏弱"
    return {
        "日线收盘": round(float(close.iloc[-1]), 2),
        "MA20": round(ma20, 2) if ma20 else None,
        "MA60": round(ma60, 2) if ma60 else None,
        "20日区间位置%": pos,
        "趋势": trend,
    }


def _factor_confirmation(signal: dict, direction: str) -> dict:
    if signal.get("state") != "ok":
        return {"状态": signal.get("state", "无模型"), "一致性": "无"}
    factor_dir = signal.get("direction")
    strength = float(signal.get("strength") or 0)
    same = (factor_dir == "LONG" and direction == "long") or (factor_dir == "SHORT" and direction == "short")
    if same and strength >= 0.3:
        consistency = "同向"
    elif factor_dir == "FLAT" or strength < 0.3:
        consistency = "弱信号"
    else:
        consistency = "反向"
    return {"方向": factor_dir, "强度": strength, "一致性": consistency}


def _screen(state: WorkflowState, direction: str) -> list[dict]:
    """候选只来自 PA 分析师；因子与日线结构只作为确认信息附在候选上。"""
    prices = state["prices"]
    levels = state.get("levels", {})
    signals = state.get("signals", {})
    decisions = state.get("pa_decisions", {})
    broker = _broker()
    equity = broker.equity(prices)
    candidates = []
    for code, name in NAMES.items():
        pa = decisions.get(code, {})
        from . import ablation

        # 规则源始终计算(兜底)；PA 处于非解释层时优先作为决策源(人工批准2026-12-22回升，混合结构)
        b = ablation.baseline_tail(code, _read(code))
        src = "tail"
        if b.get("direction") and ablation.stop_cooldown_active(code, broker.fills, datetime.now().timestamp()):
            # 止损冷却期：tail 不立即再进场，仅回踩再入场源可进（churn 实测负贡献）
            r = ablation.reentry_signal(code, _read(code), equity)
            if r:
                b, src = r, "reentry"
            else:
                b = {"direction": None, "order_type": "不下单", "reason": "止损冷却期"}
        if not b.get("direction"):
            r = ablation.reentry_signal(code, _read(code), equity)
            if r:
                b, src = r, "reentry"
        if not b.get("direction") and "盘中" in (state.get("pa_mode") or ""):
            b, src = ablation.baseline_decision(code, _read(code)), "baseline"
        if not b.get("direction"):
            fb = _factor_decision(code, signals)
            if fb:
                b, src = fb, "factor"
        pa_ov = _pa_overrides(pa, ablation.effective_role())
        if pa_ov:
            b, src = pa_ov, "pa"
        decision = {
            **pa,
            "direction": b.get("direction"),
            "order_type": b.get("order_type"),
            "stop_loss": b.get("stop"),
            "take_profit": b.get("target"),
            "trade_confidence": pa.get("trade_confidence"),
            "source": src,
            "reasoning": f"{'PA决策' if src == 'pa' else '基线'}:{b.get('reason')}｜LLM解释:{pa.get('reasoning') or ''}",
        }
        signal = signals.get(code, {})
        if decision.get("error"):
            continue
        if decision.get("direction") != direction or decision.get("order_type") not in ORDER_TYPES:
            continue
        # 时间戳校验：信号太旧（盘中>20分钟 / 日线>26小时）不作为候选，避免拥挤的过期信号驱动下单
        age_min = None
        if decision.get("analyzed_at"):
            try:
                age_min = (datetime.now() - datetime.fromisoformat(decision["analyzed_at"])).total_seconds() / 60
            except ValueError:
                age_min = None
        daily_src = decision.get("source") in ("tail", "reentry", "baseline", "factor")
        max_age = 20 if ("盘中" in (state.get("pa_mode") or "") and not daily_src) else 60 * 26
        if age_min is not None and age_min > max_age:
            store.append_funnel({"ts": datetime.now().isoformat(timespec="seconds"), "code": code, "stage": "screen", "passed": False,
                                 "reason": "signal_stale", "source": decision.get("source"), "age_min": round(age_min, 1)})
            continue
        sign = 1 if direction == "long" else -1
        limit_px = decision.get("entry_price") if decision.get("order_type") in ("限价单", "突破单") else None
        # 限价/突破单按入场价校验止损止盈：用当前价会把"入场后才成立"的目标误判为无效而丢掉
        plan_ref = float(limit_px) if limit_px else prices[code]
        r_stop, r_target, r_ok, r_why, r_metrics = entry_plan.refine_plan(
            code, direction, plan_ref, _plan_levels(state, code),
            allow_no_target=daily_src or "盘中" not in (state.get("pa_mode") or ""),
            atr_period="D1" if daily_src else "15")
        if r_ok:
            stop_px, tp_px = r_stop, r_target
        else:
            stop_px, tp_px = _stop_and_target(code, sign, plan_ref, decision.get("stop_loss"), decision.get("take_profit"))
        limits = position_limits(broker, code, plan_ref, plan_ref * (1 - sign * STOP_DISTANCE_PCT), equity, prices)
        gate_ok, gate_reason, gate_metrics = _reward_gate(broker, code, plan_ref, stop_px, tp_px)
        try:
            # 评估周期跟信号源尺度：日线级信号用D1×40根（与离线实验一致），PA盘中信号用15m×10根
            paths = ROLLOUT_PATHS_INTRADAY if ("盘中" in (state.get("pa_mode") or "") and not daily_src) else ROLLOUT_PATHS_DAILY
            df = store.load_candles(code, INTRADAY_PERIOD) if ("盘中" in (state.get("pa_mode") or "") and not daily_src) else None
            plan = rollout_symbol(code, direction, prices[code], stop_px, tp_px, limit_px,
                                  RolloutParams(paths=paths, horizon=TAIL_EXIT_DAYS if daily_src else 10), df=df)
        except Exception as exc:  # noqa: BLE001
            plan = {"error": f"{type(exc).__name__}: {exc}"}
        if daily_src and "error" not in plan:
            # rollout 块bootstrap对无目标长持有高估~252x（实测+3041 vs 真实+12），不作闸门；
            # 尾巴/再入场源以离线配对证据(e≈0.25)为准，闸门=摩擦门槛+风控墙+经理取舍
            plan["偏差提示"] = "rollout长持有偏差已知, 以离线证据为准"
            plan["建议"] = "立即入场" if gate_ok else "放弃"
        candidates.append(
            {
                "品种": name,
                "最新价": prices[code],
                "依据": [
                    label
                    for label, hit in (
                        ("价格行为分析师给出该方向的明确信号", decision.get("direction") == direction and decision.get("order_type") in ORDER_TYPES),
                    )
                    if hit
                ],
                "因子确认": _factor_confirmation(signal, direction),
                "日线结构": _daily_structure(code, prices[code]),
                "路径规划": {k: v for k, v in plan.items() if k != "参数"},
                "分析师下单类型": decision.get("order_type"),
                "信号时延分钟": round(age_min, 1) if age_min is not None else None,
                "分析师交易信心": decision.get("trade_confidence"),
                "分析师止损价": decision.get("stop_loss"),
                "分析师止盈价": decision.get("take_profit"),
                "分析师理由": decision.get("reasoning") if decision.get("order_type") in ORDER_TYPES else None,
                "因子强度": signal.get("strength") if signal.get("state") == "ok" else None,
                "支撑位": _plan_levels(state, code).get("supports", []),
                "阻力位": _plan_levels(state, code).get("resistances", []),
                "每手保证金": round(broker.required_margin(code, prices[code], 1)),
                "合约乘数": BY_CODE[code].multiplier,
                "风控可开手数": limits["max_lots"],
                "风控说明": limits["reason"],
                "来回摩擦成本": _friction_labels(broker.round_trip_cost(code, prices[code])),
                "盈亏比": gate_metrics.get("盈亏比"),
                "目标金额": gate_metrics.get("目标金额"),
                "摩擦门槛": "通过" if gate_ok else gate_reason,
                "信号源": decision.get("source") or "pa",
                "入场精修": r_metrics if r_ok else {"拒绝": r_why},
                "当前持仓手数": _signed_lots(broker, code),
            }
        )
    return candidates


def _scorecard_summary() -> dict:
    try:
        from . import scorecard

        return scorecard.summary()
    except Exception:  # noqa: BLE001
        return {}


def _friction_with_token(broker) -> dict:
    from . import token_cost

    fr = broker.friction_summary()
    tc = token_cost.summary()
    return {**fr, "token": tc["token_total"], "token_cycles": tc["token_cycles"],
            "total": round(fr["total"] + tc["token_total"], 2)}


def _friction_labels(cost: dict) -> dict:
    return {"手续费": cost["fee"], "滑点": cost["slippage"], "合计": cost["amount"], "占价格%": cost["pct_of_price"]}


def _reward_gate(broker, code: str, entry: float, stop, target) -> tuple[bool, str, dict]:
    """摩擦感知门槛：盈亏比≥MIN_REWARD_RISK 且目标金额≥MIN_TARGET_FRICTION_MULT×来回摩擦。"""
    inst = BY_CODE[code]
    friction = broker.round_trip_cost(code, entry)["amount"]
    metrics = {"来回摩擦": round(friction, 1)}
    if not isinstance(stop, (int, float)):
        return False, "缺少止损价，无法验证风险", metrics
    risk = abs(entry - stop) * inst.multiplier
    if not isinstance(target, (int, float)):
        # 尾巴单无固定目标：摩擦不能主导止损风险；离场靠止损+40天时间止损
        if risk < MIN_TARGET_FRICTION_MULT * friction:
            return False, f"止损风险 {risk:.0f} 元 < {MIN_TARGET_FRICTION_MULT:g}×摩擦 {friction:.0f} 元", metrics
        metrics.update(盈亏比=None, 目标金额=None, 风险金额=round(risk, 1))
        return True, "", metrics
    reward = abs(target - entry) * inst.multiplier
    if risk <= 0:
        return False, "止损价与入场价相同，无法验证盈亏比", metrics
    rr = reward / risk
    metrics.update(盈亏比=round(rr, 2), 目标金额=round(reward, 1), 风险金额=round(risk, 1))
    if rr < MIN_REWARD_RISK:
        return False, f"盈亏比 {rr:.2f} < {MIN_REWARD_RISK}", metrics
    if reward < MIN_TARGET_FRICTION_MULT * friction:
        return False, f"目标 {reward:.0f} 元 < {MIN_TARGET_FRICTION_MULT:g}×摩擦 {friction:.0f} 元", metrics
    return True, "", metrics


def _plan_levels(state: WorkflowState, code: str) -> dict:
    """盘中用 15m 结构位、收盘用日线结构位：目标必须在决策周期内可达。"""
    key = "levels_intraday" if "盘中" in (state.get("pa_mode") or "") else "levels"
    return (state.get(key) or {}).get(code) or {}


def long_screen(state: WorkflowState) -> dict:
    """做多工作流：筛出适合做多的品种。"""
    return {"long_candidates": _screen(state, "long")}


def short_screen(state: WorkflowState) -> dict:
    """做空工作流：筛出适合做空的品种，规则与做多对称。"""
    return {"short_candidates": _screen(state, "short")}


_PORTFOLIO_SYSTEM = """你是期货模拟盘的交易经理。你会在收盘后收到两份候选清单：做多候选和做空候选。每个候选带有最新价、开仓依据、支撑位与阻力位、每手保证金，以及账户的当前持仓和资金。
请决定收盘时每个品种的目标持仓手数：正数做多，负数做空。只列出需要持有持仓的品种，没有列出的品种会被平仓。

必须遵守的规则：
1. 所有品种的目标手数绝对值之和不得超过 {max_lots}。
2. 只能从候选清单里选择开仓对象：做多候选用正数，做空候选用负数。做空与做多是同等的选择，依据充分时同样可以开仓。
3. 开仓前核对价格位置：做多时上方不能太靠近强阻力位、下方要有支撑；做空时下方不能太靠近强支撑位、上方要有阻力。
4. 候选只是提示，不是指令。依据互相矛盾、行情不清晰或风险过大时不要开仓，空仓是合理选择。
5. 每个持仓都要给出止损价，止损距离不超过最新价的 {stop_pct}%。做多时止损价低于最新价、止盈价高于最新价；做空时止损价高于最新价、止盈价低于最新价。过远的止损会被自动收紧到 {stop_pct}%。要平掉某个持仓必须显式给 lots=0 并写明理由；漏给该品种视为维持持仓（离场由本地风控的止损/时间止损/缺口保护负责），不要因为没提到就把尾巴单平掉。
6. 摩擦成本：每个候选都标有「来回摩擦成本」，即开仓和平仓的手续费加滑点。只有当预期的盈利空间（到止盈价或到阻力位、支撑位的距离）明显大于摩擦成本时才开仓；如果预期波动与摩擦成本相差不大，交易只会白白付出成本，不要开仓。
7. 条件单：如果分析师建议限价或突破入场，而当前价并不适合立即成交，可以把这笔放进 pending 列表，由本地程序每几秒检查一次、价格触发时自动成交，不必等下一次分析。限价单：做多在价格跌到 entry_price 时成交，做空在涨到 entry_price 时成交；突破单方向相反。pending 的手数同样计入总手数上限，且该品种当前不能已有持仓。
8. 手数受风控硬约束：每个候选标有「风控可开手数」，你给的手数不得超过它；为 0 时不要开仓，也不要挂条件单。账户标有保本线，权益触及保本线会清仓停手；全部持仓的名义市值不得超过权益乘杠杆上限。
9. 止损距离受风险预算约束：一手风险 = 止损距离 × 合约乘数，候选里给出「合约乘数」，账户里给出「当日风险预算」。全部持仓的合计止损风险不得超过当日风险预算。预算很小时只能用很紧的止损，或者不开仓。
10. 如果「Harness智能体的补充意见」非空，把它当作第二位分析师的意见一并权衡；与你的判断冲突时，说明取舍理由，不要盲从。
11. 永远保留权益的 20% 作为现金储备，不得满仓。账户里给出「现金储备要求」，你提出的持仓占用保证金后剩余现金必须不低于该储备。
12. 「交易记忆」记录了你近期平仓结果和各品种战绩。参考它：某品种近期连续亏损时要更谨慎或回避；同一开仓理由反复失败时要改变做法。但不要因为一两笔亏损就完全放弃有依据的机会。
13. 决策结构：候选只来自价格行为分析师（PA）。每个候选附有「因子确认」和「日线结构」两项辅助信息——因子同向且日线同向时信心可以更强；因子反向、或日线趋势与开仓方向相反时，需要明显更强的理由才能开仓，逆势单应减半或放弃；但不要仅凭因子或均线信号开仓，也不要因为因子缺失就否定 PA 的明确信号。
14. 每个候选附带「路径规划」：基于该品种历史走势采样模拟的结果，给出立即入场、限价入场、放弃三个动作的期望收益、胜率、止损概率和成交率。期望收益为负的动作不要选；「建议」是参考——建议限价就挂 condition 单，建议立即入场就放进 targets；若你有充分理由偏离建议，在 reason 里写明。例外：信号源为 tail/reentry/baseline 的日线级尾巴单，rollout 长持有期望已知高估（块bootstrap漂移偏差），其「建议」由摩擦门槛+风控墙决定、以离线配对证据为准，你不要因 rollout 期望为负而否决它们，但也不要给它们硬加目标。
15. 杠杆自选，不是默认满配：每个 target 可带 "leverage"（1=无杠杆，2，或阶段上限）。本金低于「无杠杆线」时系统默认不加杠杆，除非把握极高；置信度一般或 rollout 建议放弃时应选 1（无杠杆）。加杠杆只在把握足、现金充裕时进行——本金少就宁可无杠杆。
16. 记分卡奖惩：账户附带「记分卡」给出各品种近期战绩分、token 成本与效率。奖励品种（分高）可适度优先与加杠杆；惩罚品种（分低）系统会自动降权/暂停，你不要逆势开仓；token 效率为负时更保守，宁可少交易也别为交易而交易。
17. 摩擦门槛（程序硬性校验，未过直接拒绝）：候选附带「盈亏比」「目标金额」「摩擦门槛」。目标金额须≥3×来回摩擦且盈亏比≥1.5，止损价与目标价必须都给（缺一个无法验证即被拒）。1:1 盈亏比要 58-64% 胜率才保本，达不到就宁可不下单，也不要做负期望的交易。日线尾巴单例外：可不设目标（靠止损+40天时间止损离场），此时门槛改按止损风险≥3×摩擦校验；不要给尾巴单硬加目标截断利润。

只输出一个 JSON 对象，不要输出其他文字，格式如下：
{{"targets":[{{"symbol":"品种名","lots":1,"leverage":1,"stop_loss":1234.5,"take_profit":1300.0,"reason":"一句话说明"}}],"pending":[{{"symbol":"品种名","direction":"做多","lots":1,"order_type":"限价单","entry_price":1230.0,"stop_loss":1205.0,"take_profit":1290.0,"reason":"一句话说明"}}],"summary":"对整体决策的简要说明"}}"""


def _parse_json(text: str) -> dict | None:
    start, end = text.find("{"), text.rfind("}")
    if start < 0 or end <= start:
        return None
    try:
        return json.loads(text[start:end + 1])
    except json.JSONDecodeError:
        return None


def _rule_manager(state: WorkflowState, broker, prices: dict, groups: dict) -> dict:
    """确定性规则经理：DeepSeek 失败时接管，或无LLM预算时的兜底。只读风控，不臆造目标。"""
    targets, pending, notes = [], [], []
    for label, sign in (("做多候选", 1), ("做空候选", -1)):
        for item in groups.get(label, []):
            name = item["品种"]
            code = CODES[name]
            if item.get("摩擦门槛") != "通过" or item.get("风控可开手数", 0) < 1:
                continue
            if isinstance(item.get("入场精修"), dict) and item["入场精修"].get("拒绝"):
                continue
            rec = (item.get("路径规划") or {}).get("建议")
            if rec == "放弃":
                continue
            levels = _plan_levels(state, code)
            zones = levels.get("supports" if sign > 0 else "resistances") or []
            entry = float(zones[0]["price"]) if zones and rec == "限价入场" else float(prices[code])
            if (sign > 0 and entry >= prices[code]) or (sign < 0 and entry <= prices[code]):
                entry = float(prices[code])
            stop, target, ok, why, _ = entry_plan.refine_plan(
                code, "long" if sign > 0 else "short", entry, levels,
                allow_no_target=item.get("信号源") in ("tail", "reentry", "baseline", "factor") or "盘中" not in (state.get("pa_mode") or ""),
                atr_period="D1" if item.get("信号源") in ("tail", "reentry", "baseline", "factor") else "15")
            if not ok:
                notes.append(f"{name}:{why}")
                continue
            gate_ok, gate_why, _ = _reward_gate(broker, code, entry, stop, target)
            if not gate_ok:
                notes.append(f"{name}:{gate_why}")
                continue
            lots = 1
            row = {"code": code, "lots": lots, "stop_loss": stop, "take_profit": target,
                   "leverage": 1, "reason": f"规则经理:{rec}"}
            if rec == "限价入场" and entry != prices[code]:
                pending.append({**row, "direction": "long" if sign > 0 else "short",
                                "order_type": "限价单", "entry_price": entry})
            else:
                targets.append(row)
    summary = "规则经理接管（无LLM）：" + ("；".join(notes) if notes else "按门槛与风控可开手数执行")
    return {"plan": {"targets": targets, "pending": pending, "summary": summary,
                     "usage": {"input_tokens": 0, "output_tokens": 0, "total_tokens": 0}}}


def portfolio(state: WorkflowState) -> dict:
    broker = _broker()
    prices = state["prices"]
    groups = {"做多候选": state.get("long_candidates", []), "做空候选": state.get("short_candidates", [])}
    allowed: dict[str, set[int]] = {}
    for label, sign in (("做多候选", 1), ("做空候选", -1)):
        for item in groups[label]:
            allowed.setdefault(item["品种"], set()).add(sign)
    positions = [
        {
            "品种": NAMES[pos.symbol],
            "手数": _signed_lots(broker, pos.symbol),
            "开仓价": pos.open_price,
            "止损价": pos.stop_loss,
            "止盈价": pos.take_profit,
        }
        for pos in broker.positions
    ]
    payload = {
        "运行模式": state.get("pa_mode", "收盘日线"),
        "价格来源": state.get("price_source", "日线收盘价"),
        "Harness智能体的补充意见": notify.harness_opinion() or "（暂无）",
        "交易记忆": memory.summary(),
        "账户": {
            "权益": round(broker.equity(prices), 2),
            "可用资金": round(broker.cash, 2),
            "总手数上限": MAX_LOTS,
            "保本线": round(floor_equity(), 2),
            "阶段": phase(),
            "当日本金": daily_principal(),
            "当日风险预算": round(risk_budget(broker.equity(prices)), 2),
            "杠杆上限": leverage_cap(),
            "现金储备要求": f"始终保留权益的 {CASH_RESERVE_PCT:.0%} 作为现金，不得用于开仓",
            "可亏额度": round(broker.equity(prices) - floor_equity(), 2),
            "名义市值上限": round(broker.equity(prices) * leverage_cap(), 2),
            "记分卡": _scorecard_summary(),
            "无杠杆线": NO_LEV_BELOW_EQUITY,
            "杠杆说明": f"标准档(2026-12-22回滚): 本金低于 {NO_LEV_BELOW_EQUITY:.0f} 元一律无杠杆；≥该线且证据源+记分卡奖励+现金余量够才到2倍；惩罚与经理请求只可下调；LLM置信度不参与",
            "当前名义市值": round(notional_value(broker, prices), 2),
        },
        "当前持仓": positions,
        "不在候选中的持仓": [pos["品种"] for pos in positions if pos["品种"] not in allowed],
        **groups,
    }
    messages = [
        {
            "role": "system",
            "content": _PORTFOLIO_SYSTEM.format(max_lots=MAX_LOTS, stop_pct=round(STOP_DISTANCE_PCT * 100, 2)),
        },
        {"role": "user", "content": json.dumps(payload, ensure_ascii=False)},
    ]
    def halt_plan(reason: str) -> dict:
        return {
            "plan": {
                "targets": [], "pending": [], "summary": reason, "halt": True,
                "usage": {"input_tokens": 0, "output_tokens": 0, "total_tokens": 0},
            }
        }

    # token不省(人工批准2026-12-19)：无候选无持仓也跑经理LLM，保持每轮有人复核
    if state.get("open_fast"):
        plan = _rule_manager(state, broker, prices, groups)["plan"]
        plan["summary"] = "开盘快速通道（规则经理，跳过LLM）：" + plan["summary"]
        return {"plan": plan}
    try:
        reply = build_llm().invoke(messages)
    except Exception as exc:  # noqa: BLE001
        # 熔断已移除：失败不再整轮停摆，改由确定性规则经理接管（风控墙不变）
        plan = _rule_manager(state, broker, prices, groups)["plan"]
        plan["summary"] = f"DeepSeek失败({type(exc).__name__})→规则经理接管；" + plan["summary"]
        return {"plan": plan}
    text = reply.content
    usage = reply.usage_metadata or {}
    parsed = _parse_json(text if isinstance(text, str) else str(text))
    targets = []
    pending = []
    gate_rejected = []
    if parsed is None:
        return halt_plan("交易经理的输出不是有效 JSON，本轮不调整持仓")
    else:
        summary = str(parsed.get("summary") or "")
        src_map = {}
        for grp in ("long_candidates", "short_candidates"):
            for c in state.get(grp) or []:
                if c.get("品种") in CODES:
                    src_map[CODES[c["品种"]]] = c.get("信号源") or "pa"
        for item in parsed.get("targets") or []:
            if not isinstance(item, dict) or item.get("symbol") not in CODES:
                continue
            try:
                lots = max(-MAX_LOTS, min(MAX_LOTS, int(item.get("lots", 0))))
            except (TypeError, ValueError):
                continue
            # 方向必须与候选清单一致，避免把做多候选做成空单
            if lots == 0 or (1 if lots > 0 else -1) not in allowed.get(item["symbol"], set()):
                continue
            code = CODES[item["symbol"]]
            entry_px = prices.get(code)
            if not entry_px:
                continue
            r_stop, r_target, r_ok, r_why, _ = entry_plan.refine_plan(
                code, "long" if lots > 0 else "short", entry_px, _plan_levels(state, code),
                allow_no_target=src_map.get(code) in ("tail", "reentry", "baseline", "factor") or "盘中" not in (state.get("pa_mode") or ""),
                atr_period="D1" if src_map.get(code) in ("tail", "reentry", "baseline", "factor") else "15")
            if not r_ok:
                gate_rejected.append({"品种": item["symbol"], "类型": "立即入场", "原因": r_why})
                continue
            gate_ok, gate_why, _ = _reward_gate(broker, code, entry_px, r_stop, r_target)
            if not gate_ok:
                gate_rejected.append({"品种": item["symbol"], "类型": "立即入场", "原因": gate_why})
                continue
            targets.append(
                {
                    "code": CODES[item["symbol"]],
                    "lots": lots,
                    "stop_loss": r_stop,
                    "take_profit": r_target,
                    "leverage": item.get("leverage"),
                    "reason": str(item.get("reason") or ""),
                }
            )
        for item in parsed.get("pending") or []:
            if not isinstance(item, dict) or item.get("symbol") not in CODES:
                continue
            sign = {"做多": 1, "做空": -1}.get(item.get("direction"), 0)
            if sign == 0 or sign not in allowed.get(item["symbol"], set()):
                continue
            if item.get("order_type") not in ("限价单", "突破单"):
                continue
            try:
                lots = max(1, min(MAX_LOTS, abs(int(item.get("lots", 1)))))
                entry = float(item.get("entry_price"))
            except (TypeError, ValueError):
                continue
            if entry <= 0:
                continue
            r_stop, r_target, r_ok, r_why, _ = entry_plan.refine_plan(
                CODES[item["symbol"]], "long" if sign > 0 else "short", entry, _plan_levels(state, CODES[item["symbol"]]),
                allow_no_target=src_map.get(CODES[item["symbol"]]) in ("tail", "reentry", "baseline", "factor") or "盘中" not in (state.get("pa_mode") or ""),
                atr_period="D1" if src_map.get(CODES[item["symbol"]]) in ("tail", "reentry", "baseline", "factor") else "15")
            if not r_ok:
                gate_rejected.append({"品种": item["symbol"], "类型": item["order_type"], "原因": r_why})
                continue
            gate_ok, gate_why, _ = _reward_gate(broker, CODES[item["symbol"]], entry, r_stop, r_target)
            if not gate_ok:
                gate_rejected.append({"品种": item["symbol"], "类型": item["order_type"], "原因": gate_why})
                continue
            pending.append(
                {
                    "code": CODES[item["symbol"]],
                    "direction": "long" if sign > 0 else "short",
                    "lots": lots,
                    "order_type": item["order_type"],
                    "entry_price": entry,
                    "stop_loss": r_stop,
                    "take_profit": r_target,
                    "reason": str(item.get("reason") or ""),
                }
            )
    return {
        "plan": {
            "targets": targets,
            "pending": pending,
            "summary": summary,
            "门槛拒绝": gate_rejected,
            "usage": {
                "input_tokens": int(usage.get("input_tokens") or 0),
                "output_tokens": int(usage.get("output_tokens") or 0),
                "total_tokens": int(usage.get("total_tokens") or 0),
            },
        }
    }


def execute(state: WorkflowState) -> dict:
    with account_lock(PAPER_ACCOUNT_PATH):
        return _execute_locked(state)


def _execute_locked(state: WorkflowState) -> dict:
    broker = _broker()
    fills_before = len(broker.fills)
    # 有实时行情时按实时价成交；用上一根日线的收盘价成交会高估效果
    from . import sources

    live, _qsrc = sources.fetch_quotes_chain(list(NAMES))
    prices = {**state["prices"], **live}
    broker.begin_day(state["date"], prices)
    roll_principal(datetime.now().strftime("%Y-%m-%d"), broker.equity(prices))

    # 时间戳校验：经理熔断、或盘中实时报价断流超 90 秒时，只跑本地风控，不开新仓/不覆盖条件单
    halt = bool(state.get("plan", {}).get("halt"))
    intraday = "盘中" in (state.get("pa_mode") or "")
    quote_age = md.quote_age_seconds()
    if intraday and quote_age is not None and quote_age > 90:
        halt = True
    from . import integrity

    if not state.get("integrity_ok", True):
        halt = True
    integrity_issues = state.get("integrity_issues") or []

    stop_fills: list[dict] = []
    for code in NAMES:
        bars = [
            {
                "date": datetime.fromtimestamp(int(row.time)).strftime("%Y-%m-%d"),
                "open": float(row.open),
                "high": float(row.high),
                "low": float(row.low),
                "close": float(row.close),
            }
            for row in _read(code).tail(250).itertuples()
        ]
        stop_fills += broker.replay_stops(code, bars)

    equity = broker.equity(prices)
    for event in enforce_caps(broker, prices):
        orders.append(
            {
                "品种": event["品种"],
                "动作": event["原因"],
                "目标手数": 0,
                "状态": "ok",
                "说明": "",
                "成交": event["成交"],
                "止损价": None,
                "止盈价": None,
                "原因": event["原因"],
            }
        )
    equity = broker.equity(prices)
    floor_hit = equity <= floor_equity()
    loss_limited = broker.day_start_equity - equity >= INITIAL_CASH * DAILY_LOSS_LIMIT_PCT
    wanted = {item["code"]: item for item in state.get("plan", {}).get("targets", [])}
    from .vol_regime import market_vol_ok

    vol_ok = market_vol_ok(list(NAMES))
    orders: list[dict] = []
    lev_ctx: dict = {}
    for grp in ("long_candidates", "short_candidates"):
        for c in state.get(grp) or []:
            code = CODES.get(c["品种"])
            if code:
                lev_ctx[code] = (c.get("信号源"), (c.get("路径规划") or {}).get("建议"))

    for code, name in NAMES.items():
        if halt:
            break
        item = wanted.get(code)
        target = item["lots"] if item else 0
        current = _signed_lots(broker, code)
        price = prices[code]
        flip_item = _pa_flip(state, code, current, vol_ok, halt, price)
        if flip_item is not None:
            item = flip_item
            target = flip_item["lots"]
        if item is None and current != 0:
            pos = next((p for p in broker.positions if p.symbol == code), None)
            orders.append(
                {
                    "品种": name,
                    "动作": "维持持仓",
                    "目标手数": current,
                    "状态": "skip",
                    "说明": "经理本轮未给该品种目标，不平仓；离场由风控守护负责",
                    "成交": [],
                    "止损价": pos.stop_loss if pos else None,
                    "止盈价": pos.take_profit if pos else None,
                    "原因": "经理未给目标，维持持仓",
                }
            )
            continue
        note = (item["reason"] if item else "") or ("经理目标0手，主动平仓" if target == 0 else "")
        if target != 0 and current == 0 and not vol_ok:
            orders.append({"品种": name, "动作": "拒绝", "目标手数": target,
                           "原因": "高波动状态过滤：截面平均ATR%高于近60日80分位，暂停新开仓"})
            store.append_funnel({"ts": datetime.now().isoformat(timespec="seconds"), "code": code, "stage": "execute", "passed": False,
                                 "reason": "vol_regime"})
            continue
        if target == 0:
            stop = target_price = None
        else:
            stop, target_price = _stop_and_target(code, 1 if target > 0 else -1, price, item.get("stop_loss"), item.get("take_profit"))

        if target == current:
            if item and current != 0:
                broker.order(code, target, price, stop, target_price, "更新止损止盈")
            continue
        # 隔夜缺口保护：动态闸——缓冲不足最坏跌停缺口才在收盘窗口强制平（日内仍由止损管）
        from .risk import gap_unsafe, gap_overnight_allowed

        if target != 0 and gap_unsafe(code, price, equity) and _contracts.flat_deadline(datetime.now()) \
                and not gap_overnight_allowed(code, price, equity, abs(target)):
            target = 0
            stop = target_price = None
            note = (note + "｜隔夜缺口保护强制平") if note else "隔夜缺口保护强制平"

        lev_used = None
        if target != 0:
            from . import scorecard

            if scorecard.suspended(code):
                reason = "记分卡惩罚：该品种近期连续亏损，暂停开仓"
                orders.append({"品种": name, "动作": "拒绝", "目标手数": target, "原因": reason})
                if current == 0:
                    continue
                target, stop, target_price = 0, None, None
        if target != 0:
            from . import scorecard
            from .execution import resolve_target

            src, rec = lev_ctx.get(code, (None, None))
            res = resolve_target(broker, code, target, price, stop, target_price, equity, prices,
                                 source=src, rec=rec, requested=item.get("leverage"),
                                 bonus=scorecard.leverage_bonus(code),
                                 loss_limited=loss_limited, floor_hit=floor_hit)
            target, stop, target_price, lev_used, reason = res["target"], res["stop"], res["tp"], res["lev"], res["reason"]
            if lev_used and lev_used <= 1.0 and reason is None:
                note = (note + "｜无杠杆") if note else "无杠杆"
            if reason:
                orders.append({"品种": name, "动作": "拒绝", "目标手数": target, "原因": reason})
                store.append_funnel({"ts": datetime.now().isoformat(timespec="seconds"), "code": code, "stage": "execute", "passed": False,
                                     "reason": "risk_reject", "detail": (reason or "")[:80]})
                if current == 0:
                    continue
                target, stop, target_price = 0, None, None

        result = broker.order(code, target, price, stop, target_price, note)
        orders.append(
            {
                "品种": name,
                "动作": _action_label(target, current),
                "目标手数": target,
                "状态": result["status"],
                "说明": result["message"],
                "成交": result["fills"],
                "止损价": stop,
                "止盈价": target_price,
                "杠杆": lev_used,
                "原因": note,
            }
        )

    # 候选在经理层静默消失(无 target 无 pending)→ 记 manager_omission
    if not halt:
        cand_names = {c.get("品种") for grp in ("long_candidates", "short_candidates") for c in (state.get(grp) or [])}
        acted_names = {NAMES[it["code"]] for it in wanted.values() if it.get("lots")} | {NAMES[p["code"]] for p in (state.get("plan", {}).get("pending") or [])}
        for nm in cand_names - acted_names:
            store.append_funnel({"ts": datetime.now().isoformat(timespec="seconds"), "name": nm, "stage": "manager", "passed": False,
                                 "reason": "manager_omission"})
    now = datetime.now()
    if not halt:
        # 合并保留未过期/未触发的旧条件单，避免每轮覆盖把等待中的挂单抹掉
        try:
            old = json.loads(PENDING_ORDERS_PATH.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            old = []
        old = [o for o in old if o.get("expires_at", "") > now.isoformat(timespec="seconds") and not broker.position(o["code"])]
        new = [
            {
                **item,
                "created_at": now.isoformat(timespec="seconds"),
                "expires_at": (now + timedelta(minutes=PENDING_TTL_MIN)).isoformat(timespec="seconds"),
            }
            for item in (state.get("plan", {}).get("pending", []) if vol_ok else [])
        ]
        new_codes = {p["code"] for p in new}
        pending = [o for o in old if o["code"] not in new_codes] + new
        from . import contracts as _ct
        from .settings import NIGHT_EXPERIENCE_MODE, NIGHT_EXPERIENCE_MIN_CONF

        if NIGHT_EXPERIENCE_MODE and intraday and _ct.in_night(now):
            kept = []
            for p in pending:
                code = p["code"]
                conf = (state.get("pa_decisions", {}).get(code) or {}).get("trade_confidence") or 0
                price = prices.get(code)
                dist = abs(p["entry_price"] / price - 1) if price else 0
                limits = position_limits(broker, code, price, p.get("stop_loss") or price * 0.98, equity, prices)
                if (conf >= NIGHT_EXPERIENCE_MIN_CONF and dist > 0.003 and limits["max_lots"] >= 1
                        and not broker.position(code) and not _ct.flat_deadline(now)):
                    sign = 1 if p["direction"] == "long" else -1
                    res = broker.order(code, sign, price, p.get("stop_loss"), p.get("take_profit"),
                                       (p.get("reason") or "") + "｜夜盘体验档市价")
                    orders.append({"品种": NAMES[code], "动作": "开多" if sign > 0 else "开空", "目标手数": sign,
                                   "状态": res["status"], "说明": res["message"], "成交": res["fills"],
                                   "止损价": p.get("stop_loss"), "止盈价": p.get("take_profit"),
                                   "原因": "夜盘体验档市价", "杠杆": 1.0})
                else:
                    kept.append(p)
            pending = kept
        PENDING_ORDERS_PATH.write_text(json.dumps(pending, ensure_ascii=False, indent=2), encoding="utf-8")
        for p in pending:
            notify.emit("pending", f"【挂单等触发】{NAMES[p['code']]} {'多' if p['direction']=='long' else '空'}{p['lots']}手 {p['order_type']} @ {p['entry_price']}（{p['expires_at'][11:16]}前有效）\n{p.get('reason','')}")
    else:
        try:
            pending = json.loads(PENDING_ORDERS_PATH.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            pending = []

    memory.ingest_fills(broker.fills[fills_before:], state.get("pa_decisions"), state.get("signals"))
    for f in broker.fills[fills_before:]:
        if (f.get("action") or "").startswith("open_"):
            od = next((o for o in orders if o["品种"] == NAMES.get(f["symbol"])), {})
            notify.emit("blackbox", notify.format_blackbox(f, od.get("止损价"), od.get("止盈价"), od.get("原因") or f.get("reason")))
    try:
        store.log_cycle(state)
        store.sync_fills(broker.fills)
    except Exception as exc:  # noqa: BLE001
        print(f"[警告] 决策/成交入库失败：{exc}", flush=True)

    account = {
        "日期": state["date"],
        "成交价来源": "实时行情" if live else "日线收盘价",
        "条件单数量": len(pending),
        "保本线": round(floor_equity(), 2),
        "阶段": phase(),
        "当日本金": daily_principal(),
        "当日风险预算": round(risk_budget(broker.equity(prices)), 2),
        "距保本线": round(broker.equity(prices) - floor_equity(), 2),
        "名义市值": round(notional_value(broker, prices), 2),
        "杠杆倍数": round(notional_value(broker, prices) / broker.equity(prices), 2) if broker.equity(prices) else None,
        "权益": round(broker.equity(prices), 2),
        "可用资金": round(broker.cash, 2),
        "累计盈亏": round(broker.equity(prices) - broker.initial_cash, 2),
        "摩擦成本": _friction_with_token(broker),
        "持仓": [
            {
                "品种": NAMES[pos.symbol],
                "方向": "多" if pos.direction == "long" else "空",
                "手数": pos.volume,
                "开仓价": pos.open_price,
                "止损价": pos.stop_loss,
                "止盈价": pos.take_profit,
            }
            for pos in broker.positions
        ],
        "止损止盈触发": stop_fills,
    }
    try:
        from . import parallel

        account["并行实盘"] = parallel.mirror_live(state, orders)
    except Exception as exc:  # noqa: BLE001
        account["并行实盘"] = {"error": f"{type(exc).__name__}: {exc}"}
    return {"orders": orders, "account": account}
