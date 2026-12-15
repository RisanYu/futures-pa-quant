"""本地推理服务启动器：预编译 llama-server（OpenAI 兼容 :8080），纯 CPU 推理小模型。

由看门狗在模型就绪且端口空闲时拉起；交易/复盘通过 workflow.llm 路由访问。
用法：python run_local_llm.py [--model path] [--port 8080] [--threads 4]
"""
from __future__ import annotations

import argparse
import socket
import subprocess
from pathlib import Path

from workflow.settings import (
    LOCAL_LLM_CTX,
    LOCAL_LLM_MODEL,
    LOCAL_LLM_PORT,
    LOCAL_LLM_THREADS,
    LOCAL_LLAMA_SERVER_EXE,
    LOCAL_MODEL_PATH,
    ROOT,
    STATE_DIR,
)


def port_busy(port: int) -> bool:
    try:
        with socket.create_connection(("127.0.0.1", port), timeout=1):
            return True
    except OSError:
        return False


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--model", default=LOCAL_MODEL_PATH)
    ap.add_argument("--port", type=int, default=LOCAL_LLM_PORT)
    ap.add_argument("--threads", type=int, default=LOCAL_LLM_THREADS)
    args = ap.parse_args()
    if port_busy(args.port):
        print("本地推理服务已在运行")
        return
    if not Path(args.model).exists():
        print(f"模型未就绪：{args.model}")
        return
    exe = Path(LOCAL_LLAMA_SERVER_EXE)
    if not exe.exists():
        print(f"llama-server 未就绪：{exe}")
        return
    STATE_DIR.mkdir(parents=True, exist_ok=True)
    with open(STATE_DIR / "local_llm.log", "a", encoding="utf-8") as log:
        subprocess.Popen(
            [str(exe), "--model", args.model, "--host", "127.0.0.1", "--port", str(args.port),
             "--alias", LOCAL_LLM_MODEL, "-ngl", "0", "-c", str(LOCAL_LLM_CTX),
             "-t", str(args.threads), "-np", "1", "--no-webui"],
            cwd=str(exe.parent), stdout=log, stderr=subprocess.STDOUT,
            creationflags=subprocess.DETACHED_PROCESS | subprocess.CREATE_NEW_PROCESS_GROUP | subprocess.CREATE_NO_WINDOW,
        )
    print(f"本地推理服务启动中：{args.model} :{args.port}")


if __name__ == "__main__":
    main()