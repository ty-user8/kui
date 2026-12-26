"""元数据过滤与三条降级的单元测试。"""

from __future__ import annotations

import unittest

from src.retrieve.filtering import FILTER_RELAXED, FilteredRetriever, MetadataFilter, apply_filter
from src.retrieve.hybrid import HybridRetriever

META = {
    "c1": {"doc_id": "d1", "category": "法律", "authority": "全国人大", "publish_date": "2020-01-01"},
    "c2": {"doc_id": "d2", "category": "行政法规", "authority": "国务院", "publish_date": "2021-06-01"},
}


class FakeBase:
    def __init__(self, hits, ready=True):
        self._hits = hits
        self.ready = ready
        self.calls = 0

    def search(self, query, top_k=5):
        self.calls += 1
        return self._hits[:top_k]


class TestMetadataFilter(unittest.TestCase):
    def test_category_filter_keeps_matching(self):
        flt = MetadataFilter(categories={"行政法规"})
        kept = apply_filter([("c1", 0.9), ("c2", 0.8)], META, flt, 5)
        self.assertEqual([item[0] for item in kept], ["c2"])

    def test_date_range_filter(self):
        flt = MetadataFilter(publish_from="2021-01-01")
        kept = apply_filter([("c1", 0.9), ("c2", 0.8)], META, flt, 5)
        self.assertEqual([item[0] for item in kept], ["c2"])

    def test_inactive_filter_passes_through(self):
        self.assertFalse(MetadataFilter().active)


class TestFilteredRetriever(unittest.TestCase):
    def test_filter_hit(self):
        retriever = FilteredRetriever(FakeBase([("c1", 0.9), ("c2", 0.8)]), lambda hits: META)
        result = retriever.search("q", 5, MetadataFilter(authorities={"国务院"}))
        self.assertEqual([item[0] for item in result.hits], ["c2"])
        self.assertEqual(result.flags, [])

    def test_empty_after_filter_relaxes_and_flags(self):
        retriever = FilteredRetriever(FakeBase([("c1", 0.9), ("c2", 0.8)]), lambda hits: META)
        result = retriever.search("q", 5, MetadataFilter(publish_from="2099-01-01"))
        self.assertEqual(len(result.hits), 2)  # 放宽后返回未过滤结果
        self.assertIn(FILTER_RELAXED, result.flags)
        self.assertTrue(result.relaxed)

    def test_no_filter_returns_base_hits(self):
        base = FakeBase([("c1", 0.9)])
        retriever = FilteredRetriever(base, lambda hits: META)
        self.assertEqual(len(retriever.search("q", 5).hits), 1)
        self.assertEqual(base.calls, 1)


class TestFallbackBM25(unittest.TestCase):
    def test_dense_error_falls_back_to_bm25(self):
        class Boom:
            ready = True

            def search(self, query, top_k=5):
                raise RuntimeError("faiss broken")

        class Bm:
            ntotal = 2

            def search(self, query, top_k=5):
                return [("c1", 1.0), ("c2", 0.5)]

        retriever = HybridRetriever(dense=Boom(), bm25=Bm(), rrf_k=60, candidate_k=20)
        hits = retriever.search("q", 5)
        self.assertTrue(hits)
        self.assertIn("FALLBACK_BM25", retriever.last_flags)


class TestNativePreFiltering(unittest.TestCase):
    def _build_fixture(self):
        import numpy as np
        from types import SimpleNamespace
        from src.index import bm25_index, faiss_index
        from src.retrieve.dense import DenseRetriever

        chunk_ids = [f"c{i}" for i in range(40)]
        # 前 38 条与查询向量 [1, 0] 高度接近，后 2 条余弦较低但仍正相关（全局 top-25 之外）
        vecs = []
        texts = []
        all_meta = {}
        for i in range(40):
            if i < 38:
                v = np.array([0.98, 0.20 - i * 0.001], dtype="float32")
                # 前 10 条包含高频「代理」词项，无前置过滤时将霸占 BM25 前列；其余填不同词项保证正 IDF
                if i < 10:
                    texts.append("代理 代理 代理 专利 发明 审查")
                else:
                    texts.append(f"法条 规范 编号{i} 责任 处罚")
                all_meta[f"c{i}"] = {
                    "doc_id": "d_law",
                    "category": "法律",
                    "authority": "全国人大",
                    "publish_date": "2020-01-01",
                }
            else:
                v = np.array([0.60, 0.80], dtype="float32")
                texts.append("代理 执业 备案 资格")
                all_meta[f"c{i}"] = {
                    "doc_id": "d_reg",
                    "category": "行政法规",
                    "authority": "国务院",
                    "publish_date": "2018-11-06",
                }
            v = v / np.linalg.norm(v)
            vecs.append(v)
        matrix = np.vstack(vecs).astype("float32")
        f_bundle = faiss_index.build(matrix, chunk_ids)
        b_bundle = bm25_index.build(texts, chunk_ids)

        class FakeEmbedder:
            def encode(self, queries):
                q = np.array([[1.0, 0.0]], dtype="float32")
                return q

        conf = SimpleNamespace(retrieval=SimpleNamespace(top_k=5))
        dense = DenseRetriever(conf, bundle=f_bundle, embedder=FakeEmbedder())
        hybrid = HybridRetriever(dense=dense, bm25=b_bundle, rrf_k=60, candidate_k=20)
        return f_bundle, b_bundle, hybrid, all_meta

    def test_faiss_bundle_prefilter_selects_only_allowed_positions(self):
        import numpy as np

        f_bundle, _, _, _ = self._build_fixture()
        q = np.array([1.0, 0.0], dtype="float32")
        hits = f_bundle.search(q, 5, allowed_positions=[38, 39])
        self.assertEqual(set(cid for cid, _ in hits), {"c38", "c39"})
        self.assertEqual(f_bundle.search(q, 5, allowed_positions=[]), [])

    def test_bm25_bundle_prefilter_scores_only_allowed_positions(self):
        _, b_bundle, _, _ = self._build_fixture()
        unfiltered = [cid for cid, _ in b_bundle.search("代理", 5)]
        self.assertTrue(all(cid not in {"c38", "c39"} for cid in unfiltered))
        hits = b_bundle.search("代理", 5, allowed_positions=[38, 39])
        self.assertEqual(set(cid for cid, _ in hits), {"c38", "c39"})
        self.assertEqual(b_bundle.search("代理", 5, allowed_positions=[]), [])

    def test_filtered_retriever_pushes_down_allowed_ids_beyond_oversample_window(self):
        _, _, hybrid, all_meta = self._build_fixture()
        retriever = FilteredRetriever(
            hybrid,
            lambda hits: {cid: all_meta[cid] for cid, _ in hits if cid in all_meta},
            all_meta=all_meta,
        )
        result = retriever.search("专利", top_k=2, flt=MetadataFilter(categories={"行政法规"}))
        self.assertEqual(set(cid for cid, _ in result.hits), {"c38", "c39"})
        self.assertEqual(result.flags, [])
        self.assertFalse(result.relaxed)

    def test_filtered_retriever_relaxes_when_no_metadata_matches_exist(self):
        _, _, hybrid, all_meta = self._build_fixture()
        retriever = FilteredRetriever(
            hybrid,
            lambda hits: {cid: all_meta[cid] for cid, _ in hits if cid in all_meta},
            all_meta=all_meta,
        )
        result = retriever.search("专利", top_k=2, flt=MetadataFilter(categories={"司法解释"}))
        self.assertEqual(len(result.hits), 2)
        self.assertIn(FILTER_RELAXED, result.flags)
        self.assertTrue(result.relaxed)


if __name__ == "__main__":
    unittest.main()
