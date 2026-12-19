from __future__ import annotations

import os
import socket
import time

from dotenv import load_dotenv
from langchain_openai import ChatOpenAI

from .settings import (
    DEEPSEEK_MODEL,
    LOCAL_LLM_MODEL,
    LOCAL_LLM_PORT,
    LOCAL_LLM_PURPOSES,
    ROOT,
)

load_dotenv(ROOT / ".env")

_local_cache = {"ts": 0.0, "ok": False}


def local_available() -> bool:
    """本地推理已退役(2026-12-19)：开关关闭直接回退 DeepSeek；开启时端口探活（30s 缓存）。"""
    from .settings import LOCAL_LLM_ENABLED

    if not LOCAL_LLM_ENABLED:
        return False
    now = time.time()
    if now - _local_cache["ts"] < 30:
        return _local_cache["ok"]
    try:
        with socket.create_connection(("127.0.0.1", LOCAL_LLM_PORT), timeout=1):
            ok = True
    except OSError:
        ok = False
    _local_cache.update(ts=now, ok=ok)
    return ok


def build_local_llm() -> ChatOpenAI | None:
    if not local_available():
        return None
    return ChatOpenAI(
        model=LOCAL_LLM_MODEL,
        api_key="local",
        base_url=f"http://127.0.0.1:{LOCAL_LLM_PORT}/v1",
        temperature=0,
        timeout=900,
        max_retries=0,
    )


def is_local(llm) -> bool:
    """本地档单槽串行：并发只会排队并撞客户端超时，故调用方应把并发降为1。"""
    return "127.0.0.1" in str(getattr(llm, "openai_api_base", ""))


def build_llm(purpose: str = "intraday") -> ChatOpenAI:
    """混合路由：配置内的用途走本地小模型（免费），其余/本地不在走 DeepSeek。"""
    if purpose in {p.strip() for p in LOCAL_LLM_PURPOSES.split(",")} and local_available():
        return build_local_llm()
    return ChatOpenAI(
        model=DEEPSEEK_MODEL,
        api_key=os.environ["DEEPSEEK_API_KEY"],
        base_url=os.environ.get("DEEPSEEK_BASE_URL", "https://api.deepseek.com"),
        temperature=0,
        reasoning_effort="low",
        timeout=120,
        max_retries=1,
    )
