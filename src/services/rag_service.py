"""协议无关的核心 RAG 应用服务层（L2）。

承接检索、生成问答、离线评测查询、增量入库与追踪读取的业务编排；
不依赖 FastAPI、CLI 或 MCP 协议细节，统一抛出 `src.infra.errors.ServiceError`，
供 `src/api/`、`src/agent/` 与 `src/mcp/` 三个上层通道共享复用。
"""

from __future__ import annotations

import json
import pathlib
import time

from src.config import ConfigError
from src.eval import runner
from src.eval.run_id import METRIC_ORDER, build_run_id, sha256_file
from src.generate import ask as generate_ask
from src.generate import guardrail
from src.infra.errors import (
    REASON_FALLBACK_BM25,
    REASON_FILTER_RELAXED,
    REASON_NO_MATCH,
    ServiceError,
)
from src.ingest.pipeline import IngestAborted, run_ingest
from src.retrieve import filtering, registry
from src.store.db import connect
from src.trace import TraceWriter, build_record, read_records

PROJECT_ROOT = pathlib.Path(__file__).resolve().parents[2]
MAX_TOP_K = 50
TRACE_LIMIT_MAX = 500
SPLITS = ("all", "dev", "holdout")
SOURCES = ("v01_subset", "full")

# filters 只接受这几个键；拼错的键必须报错，否则过滤条件会被静默忽略
FILTER_KEYS = ("doc_ids", "category", "authority", "publish_date_from", "publish_date_to")


def require_config(loader) -> object:
    """加载配置；缺环境变量等配置问题统一转成 `CONFIG_MISSING_KEY`（只给变量名）。"""
    try:
        return loader()
    except ConfigError as exc:
        raise ServiceError("CONFIG_MISSING_KEY", str(exc)) from exc


def validate_top_k(top_k: int | None, default: int) -> int:
    value = default if top_k is None else top_k
    if not 1 <= value <= MAX_TOP_K:
        raise ServiceError(
            "INVALID_REQUEST",
            "top_k 超出范围",
            {"field": "top_k", "value": value, "allowed": "1~%d" % MAX_TOP_K},
        )
    return value


def validate_query(query: str | None) -> str:
    text = (query or "").strip()
    if not text:
        raise ServiceError("INVALID_REQUEST", "query 不能为空", {"field": "query", "value": query})
    return text


def parse_filters(payload: dict | None) -> filtering.MetadataFilter:
    """把请求里的 filters（单数键）转成 `MetadataFilter`；未知键直接报错。"""
    if not payload:
        return filtering.MetadataFilter()
    unknown = [key for key in payload if key not in FILTER_KEYS]
    if unknown:
        raise ServiceError(
            "INVALID_REQUEST",
            "filters 含未知字段",
            {"field": "filters", "unknown": unknown, "allowed": list(FILTER_KEYS)},
        )

    def as_set(key: str) -> set[str] | None:
        raw = payload.get(key)
        if raw in (None, "", []):
            return None
        if isinstance(raw, str):
            return {raw}
        return {str(item) for item in raw}

    flt = filtering.MetadataFilter(
        doc_ids=as_set("doc_ids"),
        categories=as_set("category"),
        authorities=as_set("authority"),
        publish_from=(payload.get("publish_date_from") or None),
        publish_to=(payload.get("publish_date_to") or None),
    )
    for name, value in (("publish_date_from", flt.publish_from), ("publish_date_to", flt.publish_to)):
        if value and (len(value) != 10 or value[4] != "-" or value[7] != "-"):
            raise ServiceError(
                "INVALID_REQUEST",
                "%s 需为 YYYY-MM-DD" % name,
                {"field": "filters.%s" % name, "value": value},
            )
    if flt.publish_from and flt.publish_to and flt.publish_from > flt.publish_to:
        raise ServiceError(
            "INVALID_REQUEST",
            "起始日期晚于结束日期",
            {"field": "filters", "from": flt.publish_from, "to": flt.publish_to},
        )
    return flt


def _run_id_with_doc_count(conf, doc_count: int) -> str:
    run_id, _config_hash, _cfg = build_run_id(
        conf,
        sha256_file(conf.eval.cases_file),
        sha256_file(conf.corpus.manifest),
        int(doc_count),
    )
    return run_id


def current_run_id(conf, *, connect_fn=connect) -> str:
    """与离线评测复用同一配置指纹，保证检索与评测的 `run_id` 一致。"""
    db_path = conf.require_db_path()
    conn = connect_fn(db_path)
    try:
        doc_count = conn.execute("SELECT COUNT(*) FROM documents").fetchone()[0]
    finally:
        conn.close()
    return _run_id_with_doc_count(conf, int(doc_count))


def load_chunk_index(conf) -> dict[str, dict]:
    """取回 chunk 及其文档元数据；若常驻快照已就绪且库指纹匹配则直接复用内存字典。"""
    db_path = pathlib.Path(conf.require_db_path()).resolve()
    current = registry._CURRENT
    if current is not None and current.key.db_path == str(db_path):
        docs, chunks = registry._query_counts(db_path)
        if docs == current.key.doc_count and chunks == current.key.chunk_count:
            return current.chunk_index
    return registry._load_chunk_metadata(db_path)


def reason_of(hits: list, flags: list[str]) -> str | None:
    """把降级标记翻成响应里的单个 `reason`（优先级：过滤放宽 > 无结果 > 向量路降级）。"""
    if REASON_FILTER_RELAXED in flags:
        return REASON_FILTER_RELAXED
    if not hits:
        return REASON_NO_MATCH
    if REASON_FALLBACK_BM25 in flags:
        return REASON_FALLBACK_BM25
    return None


def path_of(retriever, flags: list[str]) -> str:
    """标明分数来自哪一段，便于调用方判断 score 能不能跨响应比较。"""
    if REASON_FALLBACK_BM25 in flags:
        return "bm25"
    name = type(retriever).__name__
    if name == "RerankedRetriever":
        if any(flag.startswith("FALLBACK_RERANK_") for flag in flags):
            return "fused"
        return "rerank"
    if name == "HybridRetriever":
        return "fused"
    return "dense"


def load_chunk_texts(conf, chunk_ids: list[str], *, connect_fn=connect) -> dict[str, str]:
    """取命中片段正文，供拼 Prompt；单条 SQL 一次查完，不逐条往返。"""
    if not chunk_ids:
        return {}
    conn = connect_fn(conf.require_db_path())
    try:
        placeholders = ", ".join("?" for _ in chunk_ids)
        rows = conn.execute(
            "SELECT chunk_id, text FROM chunks WHERE chunk_id IN (%s)" % placeholders, tuple(chunk_ids)
        ).fetchall()
    finally:
        conn.close()
    return {row["chunk_id"]: row["text"] for row in rows}


def get_anchors_batch(conf, chunk_ids: list[str], max_chars: int, *, connect_fn=connect) -> dict[str, dict]:
    """批量组装片段元数据、版本效力状态与截断正文：内存快照取元数据 + 单条 SQL `IN (...)` 取正文。"""
    if not chunk_ids:
        return {}
    chunk_index = load_chunk_index(conf)
    valid_ids = [cid for cid in dict.fromkeys(chunk_ids) if cid in chunk_index]
    if not valid_ids:
        return {}
    vcat = registry.validity_catalog_for_conf(conf, chunk_index)
    texts = load_chunk_texts(conf, valid_ids, connect_fn=connect_fn)
    out: dict[str, dict] = {}
    for cid in valid_ids:
        meta = chunk_index[cid]
        raw_text = texts.get(cid, "")
        vinfo = vcat.get(meta.get("doc_id"))
        out[cid] = {
            "chunk_id": cid,
            "doc_id": meta.get("doc_id"),
            "title": meta.get("title"),
            "article_no": meta.get("article_no"),
            "heading_path": meta.get("heading_path"),
            "char_start": meta.get("char_start"),
            "char_end": meta.get("char_end"),
            "text": raw_text[:max_chars],
            "truncated": len(raw_text) > max_chars,
            "max_chars": max_chars,
            "source_url": meta.get("source_url"),
            "effective_date": vinfo.effective_date or meta.get("effective_date"),
            "validity_status": vinfo.status,
            "validity_label": vinfo.label,
        }
    return out


def search(
    conf,
    query: str,
    top_k: int | None = None,
    filters: dict | None = None,
    write_trace: bool = True,
    use_rerank: bool | None = None,
    *,
    connect_fn=connect,
) -> dict:
    """VALIDATE → RETRIEVE（前置过滤 + 条号路由）→ FUSE → RERANK → RESPOND。"""
    started = time.perf_counter()
    text = validate_query(query)
    k = validate_top_k(top_k, conf.retrieval.top_k)
    flt = parse_filters(filters)

    snap = registry.get_snapshot(conf)
    retriever = snap.build_retriever(
        conf,
        use_rerank=use_rerank,
        texts_loader=lambda ids: load_chunk_texts(conf, ids, connect_fn=connect_fn),
    )
    if not retriever.ready:
        raise ServiceError("INDEX_EMPTY", "索引未建立或为空，请先跑 ingest 与 build_index")

    chunk_index = snap.chunk_index

    def meta_of(hits: list[tuple[str, float]]) -> dict[str, dict]:
        return {
            chunk_id: chunk_index.get(chunk_id)
            for chunk_id, _score in hits
            if chunk_index.get(chunk_id) is not None
        }

    wrapped = filtering.FilteredRetriever(retriever, meta_of, all_meta=chunk_index)
    result = wrapped.search(text, k, flt)
    hits = result.hits
    flags = list(result.flags) + list(getattr(retriever, "last_flags", []))

    path = path_of(retriever, flags)
    results = []
    for chunk_id, score in hits:
        meta = chunk_index.get(chunk_id) or {}
        results.append(
            {
                "chunk_id": chunk_id,
                "doc_id": meta.get("doc_id"),
                "article_no": meta.get("article_no"),
                "heading_path": meta.get("heading_path"),
                "char_start": meta.get("char_start"),
                "char_end": meta.get("char_end"),
                "score": round(float(score), 6),
                "path": path,
            }
        )

    eval_conf = (
        conf
        if use_rerank is None
        else type(conf)(
            **{
                **conf.__dict__,
                "retrieval": type(conf.retrieval)(**{**conf.retrieval.__dict__, "use_rerank": bool(use_rerank)}),
            }
        )
    )
    run_id = _run_id_with_doc_count(eval_conf, snap.key.doc_count)
    latency = {"total_ms": round((time.perf_counter() - started) * 1000, 2)}

    if write_trace:
        base = getattr(retriever, "base", retriever)
        routes = getattr(base, "last_routes", {}) or {}
        record = build_record(
            run_id=run_id,
            query_raw=text,
            query_norm=None,
            dense=routes.get("dense") or [],
            bm25=routes.get("bm25") or [],
            fused=hits if path != "rerank" else [],
            reranked=hits if path == "rerank" else None,
            latency_ms=latency,
            flags=flags,
        )
        TraceWriter(conf.paths.trace_file).write(record)

    return {
        "run_id": run_id,
        "reason": reason_of(hits, flags),
        "flags": flags,
        "results": results,
        "latency_ms": latency["total_ms"],
    }


def _dense_and_exact_signals(conf, query: str) -> tuple[float | None, bool]:
    """轻量读取当前查询在向量路 top-1 余弦分与精确条号路由是否命中，供前置拒答门控使用。"""
    try:
        snap = registry.get_snapshot(conf)
    except Exception:
        return None, False
    exact_routed = bool(
        getattr(conf.retrieval, "use_article_router", False) and snap.article_router.route(query)
    )
    if snap.faiss_bundle is None or snap.faiss_bundle.ntotal == 0:
        return None, exact_routed
    vec = snap.embedder.encode([query])[0]
    dense_hits = snap.faiss_bundle.search(vec, 1)
    top1 = float(dense_hits[0][1]) if dense_hits else None
    return top1, exact_routed


def answer(
    conf,
    query: str,
    top_k: int | None = None,
    client=None,
    use_rerank: bool | None = None,
    *,
    connect_fn=connect,
) -> dict:
    """检索 → 1-Hop 关联引用补充与版本标注 → 拼 Prompt → 模型作答 → 四门禁核验。"""
    k = validate_top_k(top_k, conf.retrieval.top_k)
    clean_query = validate_query(query)

    pre_jur = guardrail.check_pre_generation(clean_query)
    if pre_jur.abstain:
        snap = registry.get_snapshot(conf)
        return {
            "answer": pre_jur.answer,
            "citations": [],
            "citation_valid": True,
            "retrieval": {
                "run_id": _run_id_with_doc_count(conf, snap.key.doc_count),
                "reason": None,
                "flags": [pre_jur.flag] if pre_jur.flag else [],
                "results": [],
                "xref_chunk_ids": [],
            },
            "reason": pre_jur.flag,
            "model": "",
            "prompt_version": generate_ask.PROMPT_VERSION,
            "elapsed_ms": 0.0,
        }

    retrieval = search(conf, clean_query, k, write_trace=False, use_rerank=use_rerank, connect_fn=connect_fn)
    dense_top1, has_exact = _dense_and_exact_signals(conf, clean_query)
    min_dense = float(getattr(conf.retrieval, "abstention_min_dense_score", guardrail.DEFAULT_MIN_DENSE_SCORE))
    pre_conf = guardrail.check_pre_generation(
        clean_query,
        dense_top1_score=dense_top1,
        has_exact_route=has_exact,
        min_dense_score=min_dense,
    )
    if pre_conf.abstain:
        abstain_flags = list(retrieval["flags"]) + ([pre_conf.flag] if pre_conf.flag else [])
        return {
            "answer": pre_conf.answer,
            "citations": [],
            "citation_valid": True,
            "retrieval": {
                "run_id": retrieval["run_id"],
                "reason": retrieval["reason"],
                "flags": abstain_flags,
                "results": retrieval["results"],
                "xref_chunk_ids": [],
            },
            "reason": pre_conf.flag,
            "model": "",
            "prompt_version": generate_ask.PROMPT_VERSION,
            "elapsed_ms": 0.0,
        }

    hits = list(retrieval["results"])
    seed_ids = [hit["chunk_id"] for hit in hits]
    extra_ids = registry.expand_xref_for_conf(conf, seed_ids, max_extra=2)

    chunk_index = load_chunk_index(conf)
    vcat = registry.validity_catalog_for_conf(conf, chunk_index)

    context_hits: list[dict] = []
    for hit in hits:
        meta = chunk_index.get(hit["chunk_id"]) or {}
        vinfo = vcat.get(hit.get("doc_id"))
        enriched = dict(hit)
        enriched["title"] = meta.get("title") or ""
        if vinfo.label != "现行有效":
            enriched["validity_label"] = vinfo.label
        context_hits.append(enriched)

    for cid in extra_ids:
        meta = chunk_index.get(cid) or {}
        vinfo = vcat.get(meta.get("doc_id"))
        xref_hit = {
            "chunk_id": cid,
            "doc_id": meta.get("doc_id"),
            "title": meta.get("title") or "",
            "article_no": meta.get("article_no"),
            "heading_path": meta.get("heading_path"),
            "char_start": meta.get("char_start"),
            "char_end": meta.get("char_end"),
            "score": 0.0,
            "path": "xref",
        }
        if vinfo.label != "现行有效":
            xref_hit["validity_label"] = vinfo.label
        context_hits.append(xref_hit)

    version_flags = vcat.flags_for_docs([h.get("doc_id") for h in context_hits])
    merged_flags = list(retrieval["flags"])
    for flag in version_flags:
        if flag not in merged_flags:
            merged_flags.append(flag)

    texts = load_chunk_texts(conf, [hit["chunk_id"] for hit in context_hits], connect_fn=connect_fn)
    try:
        result = generate_ask.ask(conf, clean_query, context_hits, texts, client=client, root=PROJECT_ROOT)
    except generate_ask.AskError as exc:
        raise ServiceError(exc.code, exc.message) from exc
    for gflag in result.guardrail_flags:
        if gflag not in merged_flags:
            merged_flags.append(gflag)
    return {
        "answer": result.answer,
        "citations": result.citations,
        "citation_valid": result.citation_valid,
        "retrieval": {
            "run_id": retrieval["run_id"],
            "reason": retrieval["reason"],
            "flags": merged_flags,
            "results": retrieval["results"],
            "xref_chunk_ids": extra_ids,
        },
        "reason": result.reason,
        "model": result.model,
        "prompt_version": result.prompt_version,
        "elapsed_ms": result.elapsed_ms,
    }


def eval_metrics(conf, split: str = "all", *, connect_fn=connect) -> dict:
    """跑评测集并返回指标；不落 attempt 目录（那是命令行 `eval` 的职责），天然幂等。"""
    if split not in SPLITS:
        raise ServiceError("INVALID_REQUEST", "split 取值非法", {"field": "split", "value": split, "allowed": list(SPLITS)})
    result = runner.run_eval(conf, split=split)
    metrics = {name: round(float(result["metrics"].get(name, 0.0)), 6) for name in METRIC_ORDER}
    return {
        "run_id": current_run_id(conf, connect_fn=connect_fn),
        "split": split,
        "metrics": metrics,
        "unmapped": result["unmapped"],
        "unconfirmed": result["unconfirmed"],
        "case_count": result["case_count"],
    }


def ingest(conf, source: str = "v01_subset", doc_ids: list[str] | None = None) -> dict:
    """调用入库核心流水线 `run_ingest`（默认增量），重复调用不产生重复行。"""
    if source not in SOURCES:
        raise ServiceError("INVALID_REQUEST", "source 取值非法", {"field": "source", "value": source, "allowed": list(SOURCES)})
    try:
        result = run_ingest(conf, source=source, doc_ids=doc_ids)
    except IngestAborted as exc:
        detail = {"failed": exc.failed} if exc.failed else None
        raise ServiceError(exc.code, exc.message, detail) from exc
    registry.invalidate()
    return {
        "run_id": result["run_id"],
        "documents": result["documents"],
        "chunks": result["chunks"],
        "skipped": result["skipped"],
        "failed": result["failed"],
    }


def trace_items(conf, run_id: str, case_id: str | None = None, limit: int = 50) -> list[dict]:
    """读 JSONL（明细权威，不经 SQLite），按 `run_id`／`case_id` 过滤后截断。"""
    if not (run_id or "").strip():
        raise ServiceError("INVALID_REQUEST", "run_id 不能为空", {"field": "run_id"})
    if not 1 <= limit <= TRACE_LIMIT_MAX:
        raise ServiceError(
            "INVALID_REQUEST",
            "limit 超出范围",
            {"field": "limit", "value": limit, "allowed": "1~%d" % TRACE_LIMIT_MAX},
        )
    records = read_records(conf.paths.trace_file, run_id)
    if not records:
        raise ServiceError("RUN_NOT_FOUND", "trace 中没有这个 run_id 的记录", {"run_id": run_id})
    if case_id:
        records = [record for record in records if record.get("case_id") == case_id]
    items = []
    for record in records[:limit]:
        items.append(
            {
                "case_id": record.get("case_id"),
                "query_raw": record.get("query_raw"),
                "query_norm": record.get("query_norm"),
                "hit_chunk_id": record.get("hit_chunk_id"),
                "hit_rank": record.get("hit_rank"),
                "excerpt": record.get("excerpt"),
                "latency_json": json.dumps(record.get("latency_ms") or {}, ensure_ascii=False),
            }
        )
    return items


def trace_file_of(conf) -> pathlib.Path:
    return pathlib.Path(conf.paths.trace_file)
