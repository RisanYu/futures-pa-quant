"""导出某品种因子公式的历史仓位序列（tanh(factor)），供离线研究因子方向/强度。

在 AlphaMaster 环境独立子进程运行（同 alpha_worker 的 sys.path/cwd 约定）。
用法：python workflow/alpha_series.py --repo <AlphaMaster> --data-file <parquet> --strategy <best_x.json> --out <json>
"""
from __future__ import annotations

import argparse
import json
import pathlib
import sys


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--repo", required=True)
    parser.add_argument("--data-file", required=True)
    parser.add_argument("--strategy", required=True)
    parser.add_argument("--out", required=True)
    args = parser.parse_args()
    here = pathlib.Path(__file__).resolve().parent
    sys.path[:] = [p for p in sys.path if p and pathlib.Path(p).resolve() != here]
    sys.path.insert(0, args.repo)
    import numpy as np
    import torch

    from data_pipeline.parquet_manager import ParquetDataManager
    from model_core.features import MT5FeatureEngineer
    from model_core.vm import StackVM

    formula = json.loads(pathlib.Path(args.strategy).read_text(encoding="utf-8"))["formula"]
    manager = ParquetDataManager(args.data_file)
    manager.load()
    raw = manager.raw_dict
    feats = MT5FeatureEngineer.compute_features(raw)
    vm = StackVM()
    factor = vm.execute([int(t) for t in formula], feats)
    if factor is None:
        raise SystemExit("formula 无输出")
    pos = torch.tanh(factor.reshape(-1)).detach().cpu().numpy().astype(float)
    t = raw["time"].reshape(-1).detach().cpu().numpy().astype(np.int64) if "time" in raw else None
    n = len(pos)
    if t is None or len(t) != n:
        raise SystemExit(f"time 长度不匹配 pos={n}")
    pathlib.Path(args.out).write_text(json.dumps({"time": t.tolist(), "pos": [round(float(x), 4) for x in pos]}), encoding="utf-8")
    print(f"__RESULT__{len(pos)}")


if __name__ == "__main__":
    main()