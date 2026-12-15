"""本地推理服务启动器：llama.cpp server（OpenAI 兼容 :8080），CPU 推理 MoE 小模型。

由看门狗在模型就绪且端口空闲时拉起；交易/复盘通过 workflow.llm 路由访问。
用法：python run_local_llm.py [--model path] [--port 8080]
"""
from __future__ import annotations

import argparse
import socket
import subprocess
from pathlib import Path

from workflow.settings import LOCAL_LLM_PORT, LOCAL_MODEL_PATH, LOCAL_VENV_PYTHON, ROOT, STATE_DIR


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
    args = ap.parse_args()
    if port_busy(args.port):
        print("本地推理服务已在运行")
        return
    if not Path(args.model).exists():
        print(f"模型未就绪：{args.model}")
        return
    STATE_DIR.mkdir(parents=True, exist_ok=True)
    with open(STATE_DIR / "local_llm.log", "a", encoding="utf-8") as log:
        subprocess.Popen(
            [LOCAL_VENV_PYTHON, "-m", "llama_cpp.server",
             "--model", args.model, "--host", "127.0.0.1", "--port", str(args.port),
             "--n_gpu_layers", "0", "--ctx_size", "8192", "--threads", "8",
             "--chat_format", "chatml"],
            cwd=ROOT, stdout=log, stderr=subprocess.STDOUT,
            creationflags=subprocess.DETACHED_PROCESS | subprocess.CREATE_NEW_PROCESS_GROUP | subprocess.CREATE_NO_WINDOW,
        )
    print(f"本地推理服务启动中：{args.model} :{args.port}")


if __name__ == "__main__":
    main()
