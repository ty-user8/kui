"""端到端性能与召回实测基准脚本：对比常驻快照前后延迟、FP32 vs ONNX INT8 重排耗时，以及双档位召回指标与配对 Bootstrap 置信区间。

用法（项目根目录下）：
    set RAG_DB_PATH=data\\rag.db
    set HF_HOME=.cache/models
    .venv\\Scripts\\python.exe scripts/bench_step1.py
"""

from __future__ import annotations

import dataclasses
import json
import pathlib
import sys
import time

PROJECT_ROOT = pathlib.Path(__file__).resolve().parents[1]
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from src.api import service  # noqa: E402
from src.config import load  # noqa: E402
from src.eval import bootstrap, runner  # noqa: E402
from src.retrieve import registry  # noqa: E402


def _per_case_scores(eval_result: dict, kind: str) -> dict[str, float]:
    out: dict[str, float] = {}
    for item in eval_result["per_case"]:
        rank = item["hit_rank"]
        if kind == "r1":
            out[item["case_id"]] = 1.0 if rank == 1 else 0.0
        elif kind == "r3":
            out[item["case_id"]] = 1.0 if rank is not None and rank <= 3 else 0.0
        elif kind == "r5":
            out[item["case_id"]] = 1.0 if rank is not None and rank <= 5 else 0.0
        elif kind == "rr":
            out[item["case_id"]] = (1.0 / rank) if rank else 0.0
    return out


def main() -> int:
    conf = load()
    rows = runner.load_cases(conf.eval.cases_file)
    dev_cases, _ = runner.select_cases(rows, "dev")

    # 1. 模拟改造前逐请求重载（同进程内清快照跑 10 条取 p50/p95）
    registry.invalidate()
    t_cold0 = time.perf_counter()
    service.search(conf, dev_cases[0]["query"], top_k=5, write_trace=False, use_rerank=False)
    first_cold_ms = (time.perf_counter() - t_cold0) * 1000.0

    reload_ms: list[float] = []
    for case in dev_cases[:10]:
        registry.invalidate()
        t0 = time.perf_counter()
        service.search(conf, case["query"], top_k=5, write_trace=False, use_rerank=False)
        reload_ms.append((time.perf_counter() - t0) * 1000.0)

    # 2. 常驻快照预热后：默认低延迟档（80 条 dev）与前置过滤（单法规过滤）
    registry.get_snapshot(conf)
    warm_fast_ms: list[float] = []
    for case in dev_cases:
        t0 = time.perf_counter()
        service.search(conf, case["query"], top_k=5, write_trace=False, use_rerank=False)
        warm_fast_ms.append((time.perf_counter() - t0) * 1000.0)

    prefilter_ms: list[float] = []
    for case in dev_cases[:20]:
        t0 = time.perf_counter()
        service.search(
            conf,
            case["query"],
            top_k=5,
            filters={"doc_ids": [case["doc_id"]]},
            write_trace=False,
            use_rerank=False,
        )
        prefilter_ms.append((time.perf_counter() - t0) * 1000.0)

    # 3. ONNX INT8 重排档 vs PyTorch FP32 重排档（top_n=10）
    onnx_conf = dataclasses.replace(
        conf,
        model=dataclasses.replace(conf.model, rerank_backend="onnx-int8"),
        retrieval=dataclasses.replace(conf.retrieval, use_rerank=True, rerank_top_n=10),
    )
    snap = registry.get_snapshot(onnx_conf)
    onnx_reranker = snap.get_reranker(onnx_conf)
    print("ONNX Reranker ready=%s backend=%s" % (onnx_reranker.ready, onnx_reranker.backend), flush=True)

    # 预热一次 ORT 会话，再测 80 条 dev 端到端 /search(use_rerank=True)
    service.search(onnx_conf, dev_cases[0]["query"], top_k=5, write_trace=False, use_rerank=True)
    warm_onnx_ms: list[float] = []
    for case in dev_cases:
        t0 = time.perf_counter()
        service.search(onnx_conf, case["query"], top_k=5, write_trace=False, use_rerank=True)
        warm_onnx_ms.append((time.perf_counter() - t0) * 1000.0)

    torch_conf = dataclasses.replace(
        conf,
        model=dataclasses.replace(conf.model, rerank_backend="torch"),
        retrieval=dataclasses.replace(conf.retrieval, use_rerank=True, rerank_top_n=10),
    )
    snap.get_reranker(torch_conf)
    service.search(torch_conf, dev_cases[0]["query"], top_k=5, write_trace=False, use_rerank=True)
    warm_torch_ms: list[float] = []
    for case in dev_cases[:20]:
        t0 = time.perf_counter()
        service.search(torch_conf, case["query"], top_k=5, write_trace=False, use_rerank=True)
        warm_torch_ms.append((time.perf_counter() - t0) * 1000.0)

    # 恢复 ONNX 后端供后续评测复用
    snap.get_reranker(onnx_conf)

    # 4. 召回指标对比（dev 80 条 & all 100 条）与配对 Bootstrap
    prev_conf = dataclasses.replace(
        conf,
        retrieval=dataclasses.replace(conf.retrieval, use_article_router=False, use_rerank=False),
    )
    fast_conf = dataclasses.replace(
        conf,
        retrieval=dataclasses.replace(conf.retrieval, use_article_router=True, use_rerank=False),
    )

    dev_prev = runner.run_eval(prev_conf, split="dev")
    dev_fast = runner.run_eval(fast_conf, split="dev")
    dev_onnx = runner.run_eval(onnx_conf, split="dev")

    all_fast = runner.run_eval(fast_conf, split="all")
    all_onnx = runner.run_eval(onnx_conf, split="all")

    cis_onnx_vs_prev = {}
    for key, label in (("r1", "recall@1"), ("r3", "recall@3"), ("r5", "recall@5"), ("rr", "mrr")):
        left = _per_case_scores(dev_prev, key)
        right = _per_case_scores(dev_onnx, key)
        shared = sorted(set(left) & set(right))
        iv = bootstrap.paired_bootstrap([left[k] for k in shared], [right[k] for k in shared])
        iv["verdict"] = bootstrap.verdict(iv)
        cis_onnx_vs_prev[label] = iv

    summary = {
        "latency_ms": {
            "first_cold_load_ms": round(first_cold_ms, 1),
            "per_request_reload_10q": {k: round(v, 2) for k, v in bootstrap.percentiles(reload_ms).items()},
            "warm_fast_hybrid_80q": {k: round(v, 2) for k, v in bootstrap.percentiles(warm_fast_ms).items()},
            "warm_prefiltered_20q": {k: round(v, 2) for k, v in bootstrap.percentiles(prefilter_ms).items()},
            "warm_onnx_int8_rerank_80q": {k: round(v, 2) for k, v in bootstrap.percentiles(warm_onnx_ms).items()},
            "warm_torch_fp32_rerank_20q": {k: round(v, 2) for k, v in bootstrap.percentiles(warm_torch_ms).items()},
        },
        "dev_80_metrics": {
            "prev_hybrid_no_router": dev_prev["metrics"],
            "default_fast_with_router": dev_fast["metrics"],
            "high_precision_onnx_int8": dev_onnx["metrics"],
        },
        "dev_80_bootstrap_onnx_vs_prev": cis_onnx_vs_prev,
        "all_100_metrics": {
            "default_fast_with_router": all_fast["metrics"],
            "high_precision_onnx_int8": all_onnx["metrics"],
        },
    }
    print(json.dumps(summary, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
