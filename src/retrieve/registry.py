"""常驻检索资源快照注册表：消除逐请求重复加载权重、索引反序列化与 SQLite 全表扫描。

设计要点：
1. 昂贵且只读的资源（`Embedder`、FAISS `IndexBundle`、BM25 `BM25Bundle`、内存 `chunk_index`、
   `ArticleRouter`、按需加载的 `Reranker`）封装在不可变快照 `RuntimeSnapshot` 中；
2. 以 `(db_path, index_dir, faiss_mtime_ns, bm25_mtime_ns, doc_count, chunk_count, 模型配置)` 为指纹：
   指纹未变时 `O(1)` 复用同一快照；入库或重建索引后指纹变化原子替换，读请求期间绝无半截脏状态；
3. 每次检索通过 `snapshot.build_retriever(...)` 生成零 I/O 的轻量检索器外壳，使 `last_flags` /
   `last_routes` 保持请求级隔离，天然并发安全。
"""

from __future__ import annotations

import pathlib
import sqlite3
import threading
from dataclasses import dataclass, field

from src.index import bm25_index, faiss_index
from src.index.embedder import Embedder
from src.retrieve.article_router import ArticleRouter
from src.retrieve.dense import DenseRetriever
from src.retrieve.hybrid import HybridRetriever
from src.retrieve.rerank import RerankedRetriever, Reranker
from src.retrieve.validity import ValidityCatalog
from src.retrieve.xref import CrossRefGraph
from src.store.db import connect

_LOCK = threading.RLock()
_CURRENT: "RuntimeSnapshot | None" = None


@dataclass(frozen=True)
class SnapshotKey:
    db_path: str
    index_dir: str
    faiss_mtime_ns: int
    bm25_mtime_ns: int
    doc_count: int
    chunk_count: int
    embedding_name: str
    embedding_revision: str
    device: str


def _stat_mtime_ns(path: pathlib.Path) -> int:
    try:
        return path.stat().st_mtime_ns
    except FileNotFoundError:
        return -1


def _query_counts(db_path: pathlib.Path) -> tuple[int, int]:
    if not db_path.is_file():
        return 0, 0
    conn: sqlite3.Connection = connect(db_path)
    try:
        docs = int(conn.execute("SELECT COUNT(*) FROM documents").fetchone()[0])
        chunks = int(conn.execute("SELECT COUNT(*) FROM chunks").fetchone()[0])
        return docs, chunks
    except sqlite3.Error:
        return 0, 0
    finally:
        conn.close()


def _load_chunk_metadata_and_texts(db_path: pathlib.Path) -> tuple[dict[str, dict], dict[str, str]]:
    if not db_path.is_file():
        return {}, {}
    conn: sqlite3.Connection = connect(db_path)
    try:
        rows = conn.execute(
            "SELECT c.chunk_id, c.doc_id, c.seq, c.article_no, c.heading_path, c.char_start, c.char_end,"
            " c.n_chars, c.text, d.title, d.category, d.authority, d.publish_date, d.effective_date, d.source_url"
            " FROM chunks c JOIN documents d ON d.doc_id = c.doc_id"
        ).fetchall()
    finally:
        conn.close()
    meta_map: dict[str, dict] = {}
    texts_map: dict[str, str] = {}
    for row in rows:
        item = dict(row)
        texts_map[item["chunk_id"]] = item.pop("text", "") or ""
        meta_map[item["chunk_id"]] = item
    return meta_map, texts_map


def _load_chunk_metadata(db_path: pathlib.Path) -> dict[str, dict]:
    if not db_path.is_file():
        return {}
    conn: sqlite3.Connection = connect(db_path)
    try:
        rows = conn.execute(
            "SELECT c.chunk_id, c.doc_id, c.seq, c.article_no, c.heading_path, c.char_start, c.char_end,"
            " c.n_chars, d.title, d.category, d.authority, d.publish_date, d.effective_date, d.source_url"
            " FROM chunks c JOIN documents d ON d.doc_id = c.doc_id"
        ).fetchall()
    finally:
        conn.close()
    return {row["chunk_id"]: dict(row) for row in rows}


def _compute_key(conf) -> SnapshotKey:
    db_path = pathlib.Path(conf.require_db_path()).resolve()
    index_dir = pathlib.Path(conf.paths.index_dir).resolve()
    faiss_mtime = _stat_mtime_ns(index_dir / faiss_index.INDEX_FILE)
    bm25_mtime = _stat_mtime_ns(index_dir / bm25_index.BM25_FILE)
    doc_count, chunk_count = _query_counts(db_path)
    return SnapshotKey(
        db_path=str(db_path),
        index_dir=str(index_dir),
        faiss_mtime_ns=faiss_mtime,
        bm25_mtime_ns=bm25_mtime,
        doc_count=doc_count,
        chunk_count=chunk_count,
        embedding_name=conf.model.embedding_name,
        embedding_revision=conf.model.embedding_revision,
        device=conf.model.device,
    )


@dataclass
class RuntimeSnapshot:
    key: SnapshotKey
    embedder: Embedder
    faiss_bundle: faiss_index.IndexBundle | None
    bm25_bundle: bm25_index.BM25Bundle | None
    chunk_index: dict[str, dict]
    article_router: ArticleRouter
    xref_graph: CrossRefGraph
    validity_catalog: ValidityCatalog
    _reranker: Reranker | None = field(default=None, repr=False)
    _reranker_key: tuple[str, str] | None = field(default=None, repr=False)
    _reranker_lock: threading.Lock = field(default_factory=threading.Lock, repr=False)

    @property
    def ready(self) -> bool:
        has_dense = self.faiss_bundle is not None and self.faiss_bundle.ntotal > 0
        has_bm25 = self.bm25_bundle is not None and self.bm25_bundle.ntotal > 0
        return has_dense or has_bm25

    def get_reranker(self, conf) -> Reranker:
        """按需延迟加载重排模型：默认低延迟档不占用重排内存，首次请求开启后常驻复用。"""
        want_key = (conf.model.rerank_name, getattr(conf.model, "rerank_backend", "auto") or "auto")
        with self._reranker_lock:
            if self._reranker is None or self._reranker_key != want_key:
                self._reranker = Reranker(conf)
                self._reranker_key = want_key
            return self._reranker

    def format_rerank_texts(self, conf, raw_texts: dict[str, str]) -> dict[str, str]:
        """当开启标题注入时，为重排文本补齐 `《法规标题》\\n正文`，与向量索引语义口径对齐。"""
        if not bool(getattr(conf.split, "inject_title", False)):
            return raw_texts
        out: dict[str, str] = {}
        for cid, text in raw_texts.items():
            title = (self.chunk_index.get(cid) or {}).get("title") or ""
            out[cid] = ("《%s》\n%s" % (title, text)) if title else text
        return out

    def build_retriever(self, conf, *, use_rerank: bool | None = None, texts_loader=None):
        """零磁盘 I/O 组装请求级检索链（`last_flags` / `last_routes` 按实例隔离）。"""
        dense = DenseRetriever(conf, bundle=self.faiss_bundle, embedder=self.embedder)
        base = dense
        use_router = bool(getattr(conf.retrieval, "use_article_router", False))
        router = self.article_router if use_router else None
        if conf.retrieval.use_bm25 and self.bm25_bundle is not None:
            base = HybridRetriever(
                dense=dense,
                bm25=self.bm25_bundle,
                rrf_k=conf.retrieval.rrf_k,
                candidate_k=conf.retrieval.candidate_k,
                router=router,
            )
        elif router is not None and dense.ready:
            base = HybridRetriever(
                dense=dense,
                bm25=None,
                rrf_k=conf.retrieval.rrf_k,
                candidate_k=conf.retrieval.candidate_k,
                router=router,
            )

        want_rerank = conf.retrieval.use_rerank if use_rerank is None else bool(use_rerank)
        if not want_rerank:
            return base

        reranker = self.get_reranker(conf)

        def texts_of(chunk_ids: list[str]) -> dict[str, str]:
            if not chunk_ids:
                return {}
            if texts_loader is not None:
                raw = texts_loader(chunk_ids)
            else:
                raw = _fetch_texts_from_db(pathlib.Path(self.key.db_path), chunk_ids)
            return self.format_rerank_texts(conf, raw)

        return RerankedRetriever(base, reranker, texts_of, conf.retrieval.rerank_top_n)


def _fetch_texts_from_db(db_path: pathlib.Path, chunk_ids: list[str]) -> dict[str, str]:
    if not chunk_ids or not db_path.is_file():
        return {}
    conn = connect(db_path)
    try:
        placeholders = ", ".join("?" for _ in chunk_ids)
        rows = conn.execute(
            "SELECT chunk_id, text FROM chunks WHERE chunk_id IN (%s)" % placeholders,
            tuple(chunk_ids),
        ).fetchall()
    finally:
        conn.close()
    return {row["chunk_id"]: row["text"] for row in rows}


def _build_snapshot(conf, key: SnapshotKey) -> RuntimeSnapshot:
    index_dir = pathlib.Path(key.index_dir)
    try:
        f_bundle = faiss_index.load(index_dir)
    except FileNotFoundError:
        f_bundle = None
    try:
        b_bundle = bm25_index.load(index_dir)
    except FileNotFoundError:
        b_bundle = None
    embedder = Embedder(conf)
    chunk_index, raw_texts = _load_chunk_metadata_and_texts(pathlib.Path(key.db_path))
    router = ArticleRouter.from_chunk_index(chunk_index)
    xref_graph = CrossRefGraph.build(chunk_index, raw_texts, router=router)
    manifest_path = getattr(getattr(conf, "corpus", None), "manifest", None)
    validity_catalog = ValidityCatalog.from_manifest_and_chunks(manifest_path, chunk_index)
    return RuntimeSnapshot(
        key=key,
        embedder=embedder,
        faiss_bundle=f_bundle,
        bm25_bundle=b_bundle,
        chunk_index=chunk_index,
        article_router=router,
        xref_graph=xref_graph,
        validity_catalog=validity_catalog,
    )


def get_snapshot(conf) -> RuntimeSnapshot:
    """获取与当前配置及磁盘指纹一致的常驻快照；若索引缺失则不缓存空状态以便后续建库立即可见。"""
    global _CURRENT
    key = _compute_key(conf)
    current = _CURRENT
    if current is not None and current.key == key:
        return current
    with _LOCK:
        if _CURRENT is not None and _CURRENT.key == key:
            return _CURRENT
        snap = _build_snapshot(conf, key)
        if snap.ready:
            _CURRENT = snap
        return snap


def invalidate() -> None:
    """主动清空进程内缓存快照（用于入库完成后或测试重置）。"""
    global _CURRENT
    with _LOCK:
        _CURRENT = None


def validity_catalog_for_conf(conf, chunk_index: dict[str, dict] | None = None) -> ValidityCatalog:
    """优先从常驻快照取多版本效力表；快照尚未加载时由 manifest + chunk_index 轻量构建（不触发模型加载）。"""
    current = _CURRENT
    if current is not None:
        try:
            db_path = str(pathlib.Path(conf.require_db_path()).resolve())
            if current.key.db_path == db_path:
                return current.validity_catalog
        except Exception:
            pass
    manifest_path = getattr(getattr(conf, "corpus", None), "manifest", None)
    return ValidityCatalog.from_manifest_and_chunks(manifest_path, chunk_index or {})


def expand_xref_for_conf(conf, seed_chunk_ids: list[str], max_extra: int = 2) -> list[str]:
    """利用常驻快照执行 1-Hop 交叉引用展开；若快照未建立则返回空列表。"""
    if not seed_chunk_ids or max_extra <= 0:
        return []
    try:
        snap = get_snapshot(conf)
    except Exception:
        return []
    return snap.xref_graph.expand_1hop(seed_chunk_ids, max_extra=max_extra)
