"""DeepSeek 熔断器（Circuit Breaker）。

连续失败/超时达到阈值后开路：后续调用立即返回 wait，不再打 API、不阻塞下游；
冷却期满进入半开，放一个探针，成功则闭合、失败则继续开路。
状态持久化到 state/breaker.json，进程重启后仍记得开路（无状态化要求）。
PA、自我进化、交易经理共用同一只熔断器。
"""
from __future__ import annotations

import json
import threading
from datetime import datetime

from filelock import FileLock

from .settings import STATE_DIR

PATH = STATE_DIR / "breaker.json"
_LOCK = threading.Lock()


class CircuitBreaker:
    def __init__(self, name: str, fail_threshold: int = 3, cooldown: int = 300):
        self.name = name
        self.fail_threshold = fail_threshold
        self.cooldown = cooldown
        self.path = STATE_DIR / f"breaker_{name}.json"
        self.file_lock = FileLock(str(self.path) + ".lock", timeout=10)

    def _read(self) -> dict:
        try:
            return json.loads(self.path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            return {"failures": 0, "opened_at": 0.0, "last_error": ""}

    def _write(self, state: dict) -> None:
        STATE_DIR.mkdir(parents=True, exist_ok=True)
        self.path.write_text(json.dumps(state, ensure_ascii=False), encoding="utf-8")

    def allow(self) -> bool:
        """closed 或冷却期满（半开探针）时放行。"""
        with self.file_lock:
            st = self._read()
            if not st.get("opened_at"):
                return True
            return (datetime.now().timestamp() - st["opened_at"]) >= self.cooldown

    def success(self) -> None:
        with self.file_lock:
            self._write({"failures": 0, "opened_at": 0.0, "last_error": ""})

    def failure(self, reason: str) -> None:
        with self.file_lock:
            st = self._read()
            st["failures"] = int(st.get("failures", 0)) + 1
            st["last_error"] = reason[:200]
            if st["failures"] >= self.fail_threshold:
                st["opened_at"] = datetime.now().timestamp()
            self._write(st)

    def status(self) -> dict:
        with self.file_lock:
            st = self._read()
        opened = bool(st.get("opened_at"))
        remaining = max(0, int(self.cooldown - (datetime.now().timestamp() - st["opened_at"]))) if opened else 0
        return {
            "name": self.name,
            "state": "open" if opened and remaining > 0 else "half-open" if opened else "closed",
            "failures": st.get("failures", 0),
            "cooldown_remaining": remaining,
            "last_error": st.get("last_error", ""),
        }


deepseek = CircuitBreaker("deepseek", fail_threshold=3, cooldown=300)