from __future__ import annotations

import os

from dotenv import load_dotenv
from langchain_openai import ChatOpenAI

from .settings import DEEPSEEK_MODEL, ROOT

load_dotenv(ROOT / ".env")


def build_llm() -> ChatOpenAI:
    return ChatOpenAI(
        model=DEEPSEEK_MODEL,
        api_key=os.environ["DEEPSEEK_API_KEY"],
        base_url=os.environ.get("DEEPSEEK_BASE_URL", "https://api.deepseek.com"),
        temperature=0,
        reasoning_effort="low",
        timeout=120,
        max_retries=1,
    )
