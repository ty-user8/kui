"""HTTP 接口服务门面（L3）：委托 `src.services.rag_service` 执行业务逻辑，并将 `ServiceError` 转为 `ApiError`。

保持既有函数签名与 `connect` 符号兼容，彻底解除 `src/api/` 与 `src/cli/` 的横向耦合。
"""

from __future__ import annotations

import pathlib

from src.api.errors import ApiError
from src.infra.errors import ServiceError
from src.services import rag_service
from src.store.db import connect

PROJECT_ROOT = rag_service.PROJECT_ROOT
MAX_TOP_K = rag_service.MAX_TOP_K
TRACE_LIMIT_MAX = rag_service.TRACE_LIMIT_MAX
SPLITS = rag_service.SPLITS
SOURCES = rag_service.SOURCES
FILTER_KEYS = rag_service.FILTER_KEYS
reason_of = rag_service.reason_of
path_of = rag_service.path_of
load_chunk_index = rag_service.load_chunk_index
trace_file_of = rag_service.trace_file_of


def _call(fn, *args, **kwargs):
    try:
        return fn(*args, **kwargs)
    except ApiError:
        raise
    except ServiceError as exc:
        raise ApiError(exc.code, exc.message, exc.detail) from exc


def require_config(loader) -> object:
    return _call(rag_service.require_config, loader)


def validate_top_k(top_k: int | None, default: int) -> int:
    return _call(rag_service.validate_top_k, top_k, default)


def validate_query(query: str | None) -> str:
    return _call(rag_service.validate_query, query)


def parse_filters(payload: dict | None):
    return _call(rag_service.parse_filters, payload)


def current_run_id(conf) -> str:
    return _call(rag_service.current_run_id, conf, connect_fn=connect)


def load_chunk_texts(conf, chunk_ids: list[str]) -> dict[str, str]:
    return _call(rag_service.load_chunk_texts, conf, chunk_ids, connect_fn=connect)


def get_anchors_batch(conf, chunk_ids: list[str], max_chars: int) -> dict[str, dict]:
    return _call(rag_service.get_anchors_batch, conf, chunk_ids, max_chars, connect_fn=connect)


def search(
    conf,
    query: str,
    top_k: int | None = None,
    filters: dict | None = None,
    write_trace: bool = True,
    use_rerank: bool | None = None,
) -> dict:
    return _call(
        rag_service.search,
        conf,
        query,
        top_k,
        filters,
        write_trace=write_trace,
        use_rerank=use_rerank,
        connect_fn=connect,
    )


def answer(
    conf,
    query: str,
    top_k: int | None = None,
    client=None,
    use_rerank: bool | None = None,
) -> dict:
    return _call(
        rag_service.answer,
        conf,
        query,
        top_k,
        client=client,
        use_rerank=use_rerank,
        connect_fn=connect,
    )


def eval_metrics(conf, split: str = "all") -> dict:
    return _call(rag_service.eval_metrics, conf, split=split, connect_fn=connect)


def ingest(conf, source: str = "v01_subset", doc_ids: list[str] | None = None) -> dict:
    return _call(rag_service.ingest, conf, source=source, doc_ids=doc_ids)


def trace_items(conf, run_id: str, case_id: str | None = None, limit: int = 50) -> list[dict]:
    return _call(rag_service.trace_items, conf, run_id, case_id=case_id, limit=limit)
