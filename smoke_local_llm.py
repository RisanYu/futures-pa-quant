"""本地推理冒烟：起服务→探活→计时一次 PA 式调用→估 tok/s，验证混合路由可用。"""
from __future__ import annotations

import subprocess
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from workflow.llm import build_llm, local_available
from workflow.settings import LOCAL_LLM_PORT, ROOT, STATE_DIR

PROMPT = (
    "你是期货价格行为分析师。以下是玻璃日线最近5根：\n"
    "12-09 开850 高862 低846 收858\n12-10 开858 高866 低852 收864\n"
    "12-11 开864 高870 低856 收860\n12-12 开860 高868 低854 收866\n"
    "12-15 开866 高872 低860 收868\n"
    '只输出JSON：{"direction":"long/short/none","order_type":"市价单/限价单/不下单",'
    '"stop_loss":数字,"take_profit":数字,"trade_confidence":0-100,"reasoning":"一句话"}'
)


def main() -> None:
    if not local_available():
        subprocess.run([sys.executable, str(ROOT / "run_local_llm.py")], cwd=ROOT)
        for _ in range(60):
            if local_available():
                break
            time.sleep(2)
    if not local_available():
        print("本地服务未就绪（模型/编译未完成？）")
        sys.exit(2)
    llm = build_llm("daily")
    print("route model:", llm.model_name)
    t = time.time()
    reply = llm.invoke([{"role": "user", "content": PROMPT}])
    dt = time.time() - t
    usage = reply.usage_metadata or {}
    out_tok = usage.get("output_tokens", 0)
    print(f"耗时 {dt:.1f}s 输出tokens {out_tok} 约 {out_tok / dt:.1f} tok/s")
    print("回复:", str(reply.content)[:300])


if __name__ == "__main__":
    main()
