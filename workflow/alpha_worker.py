"""AlphaMaster 的训练与信号计算。

该项目的顶层包名很通用（config、utils 等），所以本文件必须在独立进程中运行：
工作目录设为 alpha_work，仓库目录放在搜索路径最前面。
"""
from __future__ import annotations

import argparse
import json
import pathlib
import sys


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--repo", required=True)
    sub = parser.add_subparsers(dest="cmd", required=True)
    train = sub.add_parser("train")
    train.add_argument("--data-file", required=True)
    train.add_argument("--steps", type=int, required=True)
    train.add_argument("--batch", type=int, required=True)
    train.add_argument("--from-scratch", action="store_true")
    signal = sub.add_parser("signal")
    signal.add_argument("--data-file", required=True)
    signal.add_argument("--strategy", required=True)
    args = parser.parse_args()

    here = pathlib.Path(__file__).resolve().parent
    sys.path[:] = [p for p in sys.path if p and pathlib.Path(p).resolve() != here]
    sys.path.insert(0, args.repo)

    if args.cmd == "train":
        from model_core.config import ModelConfig
        import train_file

        ModelConfig.REWARD_MODE = "ftmo"
        ModelConfig.TRAIN_STEPS = args.steps
        ModelConfig.BATCH_SIZE = args.batch
        engine = train_file.train_from_file(args.data_file, from_scratch=args.from_scratch)
        strategy = pathlib.Path("strategies") / f"best_{engine.target_symbol}.json"
        result = {
            "strategy": str(strategy.resolve()),
            "formula": engine.best_formula,
            "best_score": engine.best_score,
            "decoded": engine._decode_formula(engine.best_formula) if engine.best_formula else None,
        }
    else:
        from data_pipeline.parquet_manager import ParquetDataManager
        from strategy_manager.live_signal import evaluate_signal

        formula = json.loads(pathlib.Path(args.strategy).read_text(encoding="utf-8"))["formula"]
        manager = ParquetDataManager(args.data_file)
        manager.load()
        result = evaluate_signal(formula, manager.raw_dict, require_closed=False)

    print("__RESULT__" + json.dumps(result, ensure_ascii=False))


if __name__ == "__main__":
    main()
