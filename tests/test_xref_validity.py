"""M1 单测：法条内/跨法 1-Hop 交叉引用展开与同名多版本法规时效状态机。"""

from __future__ import annotations

import os
import pathlib
import unittest
from types import SimpleNamespace

from src.config import load
from src.retrieve import registry
from src.retrieve.article_router import ArticleRouter
from src.retrieve.validity import (
    FLAG_VERSION_AMENDED,
    FLAG_VERSION_NOT_YET_EFFECTIVE,
    STATUS_AMENDED,
    STATUS_EFFECTIVE,
    STATUS_NOT_YET_EFFECTIVE,
    ValidityCatalog,
)
from src.retrieve.xref import CrossRefGraph


def _sample_corpus():
    chunk_index = {
        "labor_36": {
            "chunk_id": "labor_36",
            "doc_id": "doc_labor",
            "seq": 36,
            "title": "中华人民共和国劳动法",
            "article_no": "第三十六条",
            "publish_date": "2018-12-29",
        },
        "labor_38": {
            "chunk_id": "labor_38",
            "doc_id": "doc_labor",
            "seq": 38,
            "title": "中华人民共和国劳动法",
            "article_no": "第三十八条",
            "publish_date": "2018-12-29",
        },
        "labor_39": {
            "chunk_id": "labor_39",
            "doc_id": "doc_labor",
            "seq": 39,
            "title": "中华人民共和国劳动法",
            "article_no": "第三十九条",
            "publish_date": "2018-12-29",
        },
        "audit_40": {
            "chunk_id": "audit_40",
            "doc_id": "doc_audit",
            "seq": 40,
            "title": "中华人民共和国审计法",
            "article_no": "第四十条",
            "publish_date": "2021-10-23",
        },
        "audit_reg_38": {
            "chunk_id": "audit_reg_38",
            "doc_id": "doc_audit_reg",
            "seq": 38,
            "title": "中华人民共和国审计法实施条例",
            "article_no": "第三十八条",
            "publish_date": "2010-02-11",
        },
    }
    texts = {
        "labor_36": "第三十六条　国家实行劳动者每日工作时间不超过八小时、平均每周工作时间不超过四十四小时的工时制度。",
        "labor_38": "第三十八条　用人单位应当保证劳动者每周至少休息一日。",
        "labor_39": "第三十九条　企业因生产特点不能实行本法第三十六条、第三十八条规定的，经劳动行政部门批准，可以实行其他工作和休息办法。",
        "audit_40": "第四十条　审计机关可以向政府有关部门通报或者向社会公布审计结果。",
        "audit_reg_38": "第三十八条　审计机关依照《中华人民共和国审计法》第四十条规定公布审计结果；本条例第三十八条另有规定的从其规定。",
    }
    return chunk_index, texts


class TestCrossRefGraph(unittest.TestCase):
    def setUp(self):
        chunk_index, texts = _sample_corpus()
        router = ArticleRouter.from_chunk_index(chunk_index)
        self.graph = CrossRefGraph.build(chunk_index, texts, router=router)

    def test_extracts_parallel_intra_law_references(self):
        self.assertEqual(self.graph.targets_of("labor_39"), ("labor_36", "labor_38"))

    def test_extracts_cross_law_reference_and_drops_self_loop(self):
        self.assertEqual(self.graph.targets_of("audit_reg_38"), ("audit_40",))

    def test_expand_1hop_excludes_existing_seeds_and_respects_budget(self):
        # labor_36 已在主命中里，1-hop 只应补 labor_38
        extra = self.graph.expand_1hop(["labor_39", "labor_36"], max_extra=2)
        self.assertEqual(extra, ["labor_38"])
        # 预算为 1 时最多返回 1 条
        self.assertEqual(self.graph.expand_1hop(["labor_39"], max_extra=1), ["labor_36"])


class TestValidityCatalog(unittest.TestCase):
    def _docs(self):
        return [
            {
                "doc_id": "tm_2019",
                "title": "中华人民共和国商标法",
                "publish_date": "2019-04-23",
                "effective_date": "2019-11-01",
            },
            {
                "doc_id": "tm_2026",
                "title": "中华人民共和国商标法",
                "publish_date": "2026-06-26",
                "effective_date": "2027-01-01",
            },
            {
                "doc_id": "water_2016",
                "title": "中华人民共和国水法",
                "publish_date": "2016-07-02",
                "effective_date": "2016-09-01",
            },
            {
                "doc_id": "water_2026",
                "title": "中华人民共和国水法",
                "publish_date": "2026-11-06",
                "effective_date": "2027-03-22",
            },
        ]

    def test_temporal_status_after_new_law_takes_effect(self):
        cat = ValidityCatalog.from_documents(self._docs(), as_of="2027-01-02")
        tm_old = cat.get("tm_2019")
        tm_new = cat.get("tm_2026")
        self.assertEqual(tm_old.status, STATUS_AMENDED)
        self.assertEqual(tm_old.newer_doc_id, "tm_2026")
        self.assertIn("已有新修订版", tm_old.label)
        self.assertEqual(tm_new.status, STATUS_EFFECTIVE)
        self.assertEqual(tm_new.label, "现行有效")

    def test_temporal_status_when_new_revision_is_not_yet_effective(self):
        cat = ValidityCatalog.from_documents(self._docs(), as_of="2027-01-02")
        w_old = cat.get("water_2016")
        w_new = cat.get("water_2026")
        # 2026 版水法要到 2027-03-22 才施行：在 2027-01-02 时点 2016 版仍为现行有效，但提示有待施行修订版
        self.assertEqual(w_new.status, STATUS_NOT_YET_EFFECTIVE)
        self.assertIn("2027-03-22", w_new.label)
        self.assertEqual(w_old.status, STATUS_EFFECTIVE)
        self.assertEqual(w_old.pending_revision_date, "2027-03-22")
        self.assertIn("待施行修订版", w_old.label)

    def test_version_flags_helper(self):
        cat = ValidityCatalog.from_documents(self._docs(), as_of="2027-01-02")
        self.assertEqual(cat.flags_for_docs(["tm_2026"]), [])
        self.assertEqual(cat.flags_for_docs(["tm_2019"]), [FLAG_VERSION_AMENDED])
        self.assertEqual(cat.flags_for_docs(["water_2026"]), [FLAG_VERSION_NOT_YET_EFFECTIVE])


@unittest.skipUnless(
    pathlib.Path("data/rag.db").is_file() and pathlib.Path("data/index/faiss.idx").is_file(),
    "需要本地 data/rag.db 与 data/index",
)
class TestSnapshotXrefAndValidityIntegration(unittest.TestCase):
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

    def test_snapshot_builds_real_xref_graph_and_validity_catalog(self):
        from src.api import service

        conf = load()
        snap = registry.get_snapshot(conf)
        self.assertGreaterEqual(snap.xref_graph.edge_count, 400)
        # 验证无自环
        for cid, targets in snap.xref_graph.edges.items():
            self.assertNotIn(cid, targets)

        # 验证劳动法第三十九条能 1-hop 展开出第三十六条和第三十八条
        res = service.search(conf, "企业因为生产特点特殊，能不能不按标准工时上下班", top_k=3, write_trace=False)
        seed_ids = [item["chunk_id"] for item in res["results"]]
        expanded = snap.xref_graph.expand_1hop(seed_ids, max_extra=2)
        expanded_articles = {snap.chunk_index[cid]["article_no"] for cid in expanded}
        self.assertTrue({"第三十六条", "第三十八条"} & expanded_articles)

        # 验证 get_anchors_batch 带出版本效力信息，且 /ask 扩充的 1-hop chunk 在引用白名单内
        batch = service.get_anchors_batch(conf, seed_ids[:1] + expanded[:1], max_chars=300)
        for item in batch.values():
            self.assertIn("validity_status", item)
            self.assertIn("validity_label", item)

        xref_cid = expanded[0]
        fake_llm = SimpleNamespace(
            chat=SimpleNamespace(
                completions=SimpleNamespace(
                    create=lambda **_kw: SimpleNamespace(
                        choices=[SimpleNamespace(message=SimpleNamespace(content=f"结论依据 [{xref_cid}]。"))]
                    )
                )
            )
        )
        ans = service.answer(conf, "企业因为生产特点特殊，能不能不按标准工时上下班", top_k=2, client=fake_llm)
        self.assertTrue(ans["citation_valid"])
        self.assertIn(xref_cid, ans["citations"])


if __name__ == "__main__":
    unittest.main()
