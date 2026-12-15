"""PA_Agent 两阶段分析的接入。

只使用它的提示词组装、策略路由、结果校验和决策编排。
"""
from __future__ import annotations

import contextvars
import json
import logging
import sys
import threading
import time
import types
from concurrent.futures import ThreadPoolExecutor
from dataclasses import asdict, dataclass
from datetime import datetime

from .settings import PA_ANALYSIS_BARS, PA_RECORDS_DIR, PA_REPO, PA_WORKERS, STATE_DIR
from . import market_data

logger = logging.getLogger(__name__)
LAST_DIR = STATE_DIR / "pa_last"
MAX_INCREMENTAL_BARS = 10

# 这些模块内置了备用通道，其中一部分会读取其他软件的登录凭据；
# 事件总线则依赖桌面界面库，而工作流不需要界面。
# 这里用空壳模块替换它们，保证任何代码路径都无法加载真实实现。
_BLOCKED_MODULES = (
    "pa_agent.ai.gateway_pool",
    "pa_agent.ai.backup_channel",
    "pa_agent.ai.spare_lane",
    "pa_agent.ai.builtin_pool",
    "pa_agent.ai.qclaw_connector",
    "pa_agent.ai.workbuddy_connector",
    "pa_agent.ai.trae_connector",
    "pa_agent.ai.qoder_connector",
    "pa_agent.util.event_bus",
)
_guards_ready = False
_guards_lock = threading.Lock()


def _never(*args, **kwargs):
    return False


def _install_guards() -> None:
    global _guards_ready
    with _guards_lock:
        if _guards_ready:
            return
        if str(PA_REPO) not in sys.path:
            sys.path.insert(0, str(PA_REPO))
        import pa_agent.ai  # noqa: F401  父包需先于空壳模块存在

        for full_name in _BLOCKED_MODULES:
            if full_name not in sys.modules:
                stub = types.ModuleType(full_name)
                stub.__getattr__ = lambda attr: _never
                sys.modules[full_name] = stub
        _guards_ready = True


class DeepSeekClient:
    """编排器只会用到 stream_chat 和 update_provider 两个方法。"""

    def __init__(self, llm):
        self._llm = llm

    def update_provider(self, provider) -> None:
        pass

    def stream_chat(
        self,
        messages,
        *,
        on_reasoning_token=None,
        on_content_token=None,
        cancel_token=None,
        thinking=True,
        reasoning_effort="low",
        timeout_s=600.0,
    ):
        from pa_agent.ai.llm_client import AIReply, AIUsage

        started = time.time()
        reply = self._llm.bind(reasoning_effort=reasoning_effort).invoke(messages)
        content = reply.content if isinstance(reply.content, str) else str(reply.content)
        reasoning = reply.additional_kwargs.get("reasoning_content") or ""
        usage = reply.usage_metadata or {}
        token_usage = reply.response_metadata.get("token_usage") or {}
        return AIReply(
            content=content,
            reasoning_content=reasoning,
            raw={
                "id": reply.response_metadata.get("id", ""),
                "model": reply.response_metadata.get("model_name", ""),
                "choices": [
                    {
                        "message": {"role": "assistant", "content": content, "reasoning_content": reasoning},
                        "finish_reason": reply.response_metadata.get("finish_reason"),
                    }
                ],
                "usage": token_usage,
            },
            usage=AIUsage(
                prompt_tokens=int(usage.get("input_tokens") or 0),
                cached_prompt_tokens=int(token_usage.get("prompt_cache_hit_tokens") or 0),
                completion_tokens=int(usage.get("output_tokens") or 0),
                total_tokens=int(usage.get("total_tokens") or 0),
            ),
            request_id=reply.response_metadata.get("id", "") or "",
            latency_ms=(time.time() - started) * 1000,
        )


def _build_orchestrator(llm):
    from pa_agent.ai.json_validator import JsonValidator
    from pa_agent.ai.prompt_assembler import PromptAssembler
    from pa_agent.ai.router import route_strategy_files
    from pa_agent.config.paths import EXPERIENCE_DIR, PROMPT_DIR
    from pa_agent.config.settings import Settings
    from pa_agent.orchestrator.two_stage import TwoStageOrchestrator
    from pa_agent.records.experience_reader import ExperienceReader
    from pa_agent.records.pending_writer import PendingWriter

    class SafeOrchestrator(TwoStageOrchestrator):
        """关闭编排器自带的备用通道，模型请求只发给 DeepSeek。"""

        def _apply_ark_rotation(self) -> None:
            pass

        def _spare_lane_eligible(self) -> bool:
            return False

        def _try_spare_lane_stage(self, *args, **kwargs):
            return None

        def _try_workbuddy_fallback(self, *args, **kwargs) -> bool:
            return False

        def _try_qclaw_fallback(self, *args, **kwargs) -> bool:
            return False

        def _try_trae_fallback(self, *args, **kwargs) -> bool:
            return False

        def _stream_chat_resilient(
            self,
            messages,
            *,
            on_reasoning_token=None,
            on_content_token=None,
            cancel_token=None,
            thinking=True,
            reasoning_effort="low",
            **unused,
        ):
            return self._client.stream_chat(
                messages,
                on_reasoning_token=on_reasoning_token,
                on_content_token=on_content_token,
                cancel_token=cancel_token,
                thinking=thinking,
                reasoning_effort=reasoning_effort,
            )

    settings = Settings()
    experience_reader = ExperienceReader(experience_dir=EXPERIENCE_DIR)
    assembler = PromptAssembler(
        prompt_dir=PROMPT_DIR,
        experience_reader=experience_reader,
        prompt_settings=settings.prompt,
    )
    return SafeOrchestrator(
        client=DeepSeekClient(llm),
        assembler=assembler,
        router=route_strategy_files,
        validator=JsonValidator(settings),
        pending_writer=PendingWriter(pending_dir=PA_RECORDS_DIR, api_key=""),
        exp_reader=experience_reader,
        settings=settings,
    )


@dataclass
class PADecision:
    code: str
    name: str
    order_type: str | None
    direction: str | None
    entry_price: float | None
    stop_loss: float | None
    take_profit: float | None
    trade_confidence: int | None
    diagnosis_confidence: int | None
    estimated_win_rate: int | None
    reasoning: str
    diagnosis_summary: str
    usage: dict
    error: str | None = None
    mode: str = "full"
    analyzed_at: str = ""
    bar_ts: int | None = None

    def to_dict(self) -> dict:
        return asdict(self)


def _wait_decision(code: str, name: str, reason: str) -> PADecision:
    """熔断/超时时的安全返回：不下单、不阻塞，下游按空候选处理。"""
    return PADecision(
        code=code, name=name, order_type="等待", direction=None,
        entry_price=None, stop_loss=None, take_profit=None,
        trade_confidence=None, diagnosis_confidence=None, estimated_win_rate=None,
        reasoning=reason, diagnosis_summary="", usage={}, error=None, mode="wait",
        analyzed_at=datetime.now().isoformat(timespec="seconds"),
    )


_DIRECTION = {"做多": "long", "做空": "short"}


def _save_last(code: str, timeframe: str, record, newest_ts: int) -> None:
    try:
        LAST_DIR.mkdir(parents=True, exist_ok=True)
        (LAST_DIR / f"{code}_{timeframe}.json").write_text(
            json.dumps({"newest_ts": newest_ts, "record": record.model_dump()}, ensure_ascii=False),
            encoding="utf-8",
        )
    except OSError:
        pass


def _load_last(code: str, timeframe: str):
    from pa_agent.records.schema import AnalysisRecord

    try:
        data = json.loads((LAST_DIR / f"{code}_{timeframe}.json").read_text(encoding="utf-8"))
        return AnalysisRecord.model_validate(data["record"]), int(data["newest_ts"])
    except (OSError, json.JSONDecodeError, KeyError, ValueError, Exception):
        return None, None


def _decision_from_record(code: str, name: str, record, error: str | None = None) -> PADecision:
    decision = ((record.stage2_decision or {}).get("decision") or {}) if record.stage2_decision else {}
    exception = record.exception
    return PADecision(
        code=code,
        name=name,
        order_type=decision.get("order_type"),
        direction=_DIRECTION.get(decision.get("order_direction")),
        entry_price=decision.get("entry_price"),
        stop_loss=decision.get("stop_loss_price"),
        take_profit=decision.get("take_profit_price"),
        trade_confidence=decision.get("trade_confidence"),
        diagnosis_confidence=decision.get("diagnosis_confidence"),
        estimated_win_rate=decision.get("estimated_win_rate"),
        reasoning=decision.get("reasoning") or "",
        diagnosis_summary=(record.stage2_decision or {}).get("diagnosis_summary") or "",
        usage=record.usage_total or {},
        error=error or (f"{exception.get('stage')}: {exception.get('message')}" if exception else None),
    )


def analyze_one(llm, code: str, name: str, bars, timeframe: str = "1d", bars_n: int = PA_ANALYSIS_BARS, previous_record=None, incremental_count: int = 0, save_last: bool = True) -> PADecision:
    _install_guards()
    from pa_agent.data.snapshot import INDICATOR_WARMUP_BARS, build_analysis_frame
    from pa_agent.util.threading import CancelToken

    from .breaker import deepseek

    if not deepseek.allow():
        return _wait_decision(code, name, "DeepSeek 熔断中，本轮等待")
    frame = build_analysis_frame(bars, bars_n, name, timeframe)
    if frame is None:
        raise ValueError("K 线数量不足，无法构建分析快照")
    orchestrator = _build_orchestrator(llm)
    try:
        record = orchestrator.submit(
            frame, CancelToken(), lambda event: None,
            previous_record=previous_record,
            incremental_new_bar_count=incremental_count or None,
        )
    except Exception as exc:  # noqa: BLE001
        deepseek.failure(f"{type(exc).__name__}: {exc}")
        return _wait_decision(code, name, f"调用失败/超时：{type(exc).__name__}")
    if record.exception:
        deepseek.failure(str(record.exception))
        return _wait_decision(code, name, f"分析异常：{record.exception}")
    deepseek.success()
    if save_last:
        _save_last(code, timeframe, record, bars[0].ts_open)
    decision = _decision_from_record(code, name, record)
    decision.analyzed_at = datetime.now().isoformat(timespec="seconds")
    decision.bar_ts = int(bars[0].ts_open // 1000)
    return decision


def analyze_many(llm, frames: dict[str, object], names: dict[str, str], timeframe: str = "1d", bars_n: int | None = None, intraday: bool = False) -> dict[str, PADecision]:
    """并发分析多个品种，单个品种出错不影响其他品种。

    盘中模式启用增量分析：无新增收盘 K 线直接复用上一轮结论；
    新增 1-10 根且连续时走增量；其余全量。
    """
    _install_guards()
    from pa_agent.data.snapshot import INDICATOR_WARMUP_BARS

    bars_n = bars_n or PA_ANALYSIS_BARS
    results: dict[str, PADecision] = {}

    def run(code: str) -> PADecision:
        try:
            bars = market_data.pa_bars(frames[code], bars_n + INDICATOR_WARMUP_BARS)
            previous, incremental = None, 0
            mode = "full"
            if intraday:
                prev, prev_ts = _load_last(code, timeframe)
                if prev is not None and prev_ts:
                    newer = [b for b in bars if b.ts_open > prev_ts]
                    if not newer:
                        reused = _decision_from_record(code, names[code], prev)
                        reused.mode = "reuse"
                        reused.analyzed_at = datetime.now().isoformat(timespec="seconds")
                        reused.bar_ts = int(prev_ts // 1000)
                        return reused
                    interval = bars[0].ts_open - bars[1].ts_open if len(bars) > 1 else 0
                    contiguous = interval > 0 and newer[-1].ts_open == prev_ts + interval
                    if len(newer) <= MAX_INCREMENTAL_BARS and contiguous:
                        previous, incremental = prev, len(newer)
                        mode = "incremental"
            decision = analyze_one(llm, code, names[code], bars, timeframe, bars_n, previous, incremental)
            decision.mode = mode
            return decision
        except Exception as exc:  # noqa: BLE001
            logger.exception("PA_Agent 分析 %s 失败", code)
            return PADecision(
                code=code,
                name=names[code],
                order_type=None,
                direction=None,
                entry_price=None,
                stop_loss=None,
                take_profit=None,
                trade_confidence=None,
                diagnosis_confidence=None,
                estimated_win_rate=None,
                reasoning="",
                diagnosis_summary="",
                usage={},
                error=f"{type(exc).__name__}: {exc}",
            )

    # 每个线程需要独立的上下文副本，运行记录才能归属到当前节点之下
    tasks = [(code, contextvars.copy_context()) for code in frames]

    def submit(pair) -> PADecision:
        code, context = pair
        return context.run(run, code)

    from .llm import is_local

    workers = 1 if is_local(llm) else PA_WORKERS
    with ThreadPoolExecutor(max_workers=workers) as executor:
        for (code, _), decision in zip(tasks, executor.map(submit, tasks)):
            results[code] = decision
    return results


_COMPACT_RULES = (
    "规则：止损距离≤现价2%；目标锚定近期结构高低点且盈亏比≥1.5；"
    "限价入场距现价≤0.5%，否则用市价单或不下单；没有正期望结构就不下单。"
    '只输出JSON：{"direction":"long/short/none","order_type":"市价单/限价单/不下单",'
    '"entry_price":数字,"stop_loss":数字,"take_profit":数字,"trade_confidence":0-100,"reasoning":"一句话"}'
)


def analyze_compact(llm, code: str, name: str, bars, timeframe: str = "1d") -> PADecision:
    """本地小模型专用紧凑PA：只喂100根K线+规则（~3k token）。

    上游编排器整包加载 prompt_engineering 语料（~18万token），超出本地ctx；
    紧凑路径与 DeepSeek 全量路径做配对对照，验证免费本地能否替代。
    """
    from .breaker import deepseek

    if not deepseek.allow():
        return _wait_decision(code, name, "熔断中，本轮等待")
    sel = list(bars)[-PA_ANALYSIS_BARS:]
    lines = "\n".join(
        f"{datetime.fromtimestamp(b.ts_open / 1000):%m-%d} 开{b.open:.0f} 高{b.high:.0f} 低{b.low:.0f} 收{b.close:.0f}"
        for b in sel
    )
    prompt = f"你是期货价格行为分析师。{name} {timeframe} 最近{len(sel)}根：\n{lines}\n{_COMPACT_RULES}"
    try:
        reply = llm.invoke([{"role": "user", "content": prompt}])
    except Exception as exc:  # noqa: BLE001
        deepseek.failure(f"{type(exc).__name__}: {exc}")
        return _wait_decision(code, name, f"调用失败/超时：{type(exc).__name__}")
    deepseek.success()
    usage = reply.usage_metadata or {}
    raw = str(reply.content).strip()
    if raw.startswith("```"):
        raw = raw.split("```")[1].removeprefix("json").strip()
    try:
        d = json.loads(raw)
    except (json.JSONDecodeError, TypeError):
        return PADecision(code=code, name=name, order_type=None, direction=None, entry_price=None,
                          stop_loss=None, take_profit=None, trade_confidence=None, diagnosis_confidence=None,
                          estimated_win_rate=None, reasoning="", diagnosis_summary="", usage=usage,
                          error="JSON解析失败", analyzed_at=datetime.now().isoformat(timespec="seconds"))
    direction = d.get("direction") if d.get("direction") in ("long", "short") else None
    order_type = d.get("order_type") if d.get("order_type") in ("市价单", "限价单", "突破单", "不下单") else None

    def num(k):
        v = d.get(k)
        return float(v) if isinstance(v, (int, float)) else None

    return PADecision(
        code=code, name=name, order_type=order_type, direction=direction,
        entry_price=num("entry_price"), stop_loss=num("stop_loss"), take_profit=num("take_profit"),
        trade_confidence=d.get("trade_confidence") if isinstance(d.get("trade_confidence"), (int, float)) else None,
        diagnosis_confidence=None, estimated_win_rate=None,
        reasoning=str(d.get("reasoning") or "")[:280], diagnosis_summary="", usage=usage,
        analyzed_at=datetime.now().isoformat(timespec="seconds"),
        bar_ts=int(sel[-1].ts_open // 1000) if sel else None,
    )
