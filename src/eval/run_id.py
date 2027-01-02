"""评测配置指纹（`run_id`）与产物序列化核心逻辑（L1）。

`run_id` 只由配置与输入指纹决定（不含时间戳），供离线评测命令行与在线应用服务共同复用，
避免任何适配器层直接依赖 `src.cli.eval`。
"""

from __future__ import annotations

import hashlib
import json
import pathlib

from src.infra.hashing import sha256_file

METRIC_ORDER = ("recall@1", "recall@3", "recall@5", "mrr", "ndcg@5", "hitrate@5")
METRIC_NOTE = (
    "单 gold 口径下 Recall@k 与 HitRate@k 数值相同：一条 query 只有一个相关目标，"
    "命中即 1、否则 0，两者共用同一判定；保留两个名字是因为报告中含义不同。"
)


def build_run_id(conf, cases_sha: str, corpus_sha: str, doc_count: int) -> tuple[str, str, str]:
    """返回（run_id, config_hash, 规范串）。"""
    cfg = (
        "seed=%d;model=%s@%s;chunk=%d/%d;topk=%d;cases=%s;corpus=%s;docs=%d;nv=%d"
        % (
            conf.run.seed,
            conf.model.embedding_name,
            conf.model.embedding_revision,
            conf.split.chunk_size,
            conf.split.overlap,
            conf.retrieval.top_k,
            cases_sha,
            corpus_sha,
            doc_count,
            conf.run.normalizer_version,
        )
    )
    inject_title = bool(getattr(conf.split, "inject_title", False))
    if conf.split.strategy != "fixed" or inject_title:
        cfg += ";strategy=%s;title=%d" % (conf.split.strategy, int(inject_title))
    if bool(getattr(conf.retrieval, "use_article_router", False)):
        cfg += ";router=1"
    if bool(getattr(conf.retrieval, "use_rerank", False)):
        cfg += ";rerank=1/topn=%d" % int(conf.retrieval.rerank_top_n)
    config_hash = hashlib.sha256(cfg.encode("utf-8")).hexdigest()
    return "r" + config_hash[:12], config_hash, cfg


def next_attempt(run_dir: pathlib.Path) -> int:
    if not run_dir.is_dir():
        return 1
    existing = [int(p.name.split("-")[1]) for p in run_dir.glob("attempt-*") if p.name.split("-")[1].isdigit()]
    return max(existing, default=0) + 1


def write_json(path: pathlib.Path, payload: dict) -> None:
    path.write_text(json.dumps(payload, ensure_ascii=False, indent=2, sort_keys=True) + "\n", encoding="utf-8")


__all__ = [
    "METRIC_NOTE",
    "METRIC_ORDER",
    "build_run_id",
    "next_attempt",
    "sha256_file",
    "write_json",
]
