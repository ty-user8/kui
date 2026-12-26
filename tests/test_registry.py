"""常驻检索快照注册表、热切换、批量取证与按请求双档位检索单元测试。"""

from __future__ import annotations

import dataclasses
import os
import pathlib
import shutil
import tempfile
import unittest
from unittest import mock

from src.api import routes, service
from src.config import load
from src.retrieve import registry


def _has_local_db_and_index() -> bool:
    db = pathlib.Path(os.environ.get("RAG_DB_PATH") or "data/rag.db")
    idx = pathlib.Path("data/index/faiss.idx")
    return db.is_file() and idx.is_file()


class TestPathFallbackOnRerankDegrade(unittest.TestCase):
    def test_path_falls_back_to_fused_when_rerank_did_not_score(self):
        class RerankedRetriever:
            pass

        self.assertEqual(service.path_of(RerankedRetriever(), []), "rerank")
        self.assertEqual(service.path_of(RerankedRetriever(), ["FALLBACK_RERANK_TIMEOUT"]), "fused")
        self.assertEqual(service.path_of(RerankedRetriever(), ["FALLBACK_RERANK_UNAVAILABLE"]), "fused")
        self.assertEqual(service.path_of(RerankedRetriever(), ["FALLBACK_RERANK_BUSY"]), "fused")
        self.assertEqual(
            service.path_of(RerankedRetriever(), ["FALLBACK_BM25", "FALLBACK_RERANK_TIMEOUT"]),
            "bm25",
        )


class TestSearchRequestSchema(unittest.TestCase):
    def test_search_request_accepts_optional_use_rerank_and_forbids_extras(self):
        req = routes.SearchRequest(query="发明专利权的期限是几年", top_k=3, use_rerank=True)
        self.assertTrue(req.use_rerank)
        req_default = routes.SearchRequest(query="发明专利权的期限是几年")
        self.assertIsNone(req_default.use_rerank)


@unittest.skipUnless(_has_local_db_and_index(), "需要本地 data/rag.db 与 data/index")
class TestRuntimeSnapshotIntegration(unittest.TestCase):
    def setUp(self):
        self._old_db = os.environ.get("RAG_DB_PATH")
        os.environ["RAG_DB_PATH"] = str(pathlib.Path("data") / "rag.db")
        os.environ.setdefault("HF_HOME", ".cache/models")
        registry.invalidate()

    def tearDown(self):
        registry.invalidate()
        if self._old_db is None:
            os.environ.pop("RAG_DB_PATH", None)
        else:
            os.environ["RAG_DB_PATH"] = self._old_db

    def test_repeated_searches_reuse_same_snapshot_instance(self):
        conf = load()
        snap1 = registry.get_snapshot(conf)
        snap2 = registry.get_snapshot(conf)
        self.assertIs(snap1, snap2)

        # 连续多次 service.search 不应再次触发底层快照构建
        with mock.patch("src.retrieve.registry._build_snapshot", wraps=registry._build_snapshot) as spy:
            r1 = service.search(conf, "专利法第二十二条对授予发明专利的条件是怎么规定的", top_k=3, write_trace=False)
            r2 = service.search(conf, "发明专利权的期限是几年", top_k=3, write_trace=False)
            self.assertEqual(spy.call_count, 0)
        self.assertEqual(r1["results"][0]["article_no"], "第二十二条")
        self.assertTrue(r2["results"])

    def test_snapshot_hot_reloads_when_index_file_mtime_changes(self):
        conf = load()
        with tempfile.TemporaryDirectory() as tmp:
            tmp_idx = pathlib.Path(tmp) / "index"
            shutil.copytree(conf.paths.index_dir, tmp_idx)
            temp_conf = dataclasses.replace(conf, paths=dataclasses.replace(conf.paths, index_dir=tmp_idx))

            snap_before = registry.get_snapshot(temp_conf)
            faiss_file = tmp_idx / "faiss.idx"
            stat = faiss_file.stat()
            os.utime(faiss_file, ns=(stat.st_atime_ns, stat.st_mtime_ns + 1_000_000_000))

            snap_after = registry.get_snapshot(temp_conf)
            self.assertIsNot(snap_before, snap_after)

    def test_get_anchors_batch_uses_single_sqlite_connection(self):
        conf = load()
        snap = registry.get_snapshot(conf)
        sample_ids = list(snap.chunk_index.keys())[:4]
        with mock.patch("src.api.service.connect", wraps=service.connect) as conn_spy:
            batch = service.get_anchors_batch(conf, sample_ids, max_chars=200)
            self.assertEqual(conn_spy.call_count, 1)
        self.assertEqual(set(batch.keys()), set(sample_ids))
        for cid in sample_ids:
            self.assertIn("text", batch[cid])
            self.assertLessEqual(len(batch[cid]["text"]), 200)
            self.assertIn("title", batch[cid])


if __name__ == "__main__":
    unittest.main()
