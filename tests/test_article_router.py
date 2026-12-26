"""基于语料标题自动派生的精确法条号路由与加权 RRF 单元测试。"""

from __future__ import annotations

import unittest

from src.retrieve.article_router import ArticleRouter, int_to_cn, normalize_article_no
from src.retrieve.hybrid import EXACT_ROUTE_WEIGHT, HybridRetriever, fuse


def _sample_chunks() -> dict[str, dict]:
    return {
        "pat_22": {
            "chunk_id": "pat_22",
            "doc_id": "doc_patent",
            "seq": 22,
            "title": "中华人民共和国专利法",
            "article_no": "第二十二条",
            "publish_date": "2020-10-17",
        },
        "pat_25": {
            "chunk_id": "pat_25",
            "doc_id": "doc_patent",
            "seq": 25,
            "title": "中华人民共和国专利法",
            "article_no": "第二十五条",
            "publish_date": "2020-10-17",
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
        "tm_old_21": {
            "chunk_id": "tm_old_21",
            "doc_id": "doc_tm_2013",
            "seq": 21,
            "title": "中华人民共和国商标法",
            "article_no": "第二十一条",
            "publish_date": "2013-08-30",
        },
        "tm_new_21": {
            "chunk_id": "tm_new_21",
            "doc_id": "doc_tm_2019",
            "seq": 21,
            "title": "中华人民共和国商标法",
            "article_no": "第二十一条",
            "publish_date": "2019-04-23",
        },
        "civil_1079": {
            "chunk_id": "civil_1079",
            "doc_id": "doc_civil",
            "seq": 1079,
            "title": "中华人民共和国民法典",
            "article_no": "第一千零七十九条",
            "publish_date": "2020-05-28",
        },
        "crim_101_1": {
            "chunk_id": "crim_101_1",
            "doc_id": "doc_crim",
            "seq": 102,
            "title": "中华人民共和国刑法",
            "article_no": "第一百零一条之一",
            "publish_date": "2020-12-26",
        },
    }


class TestChineseNumeralNormalization(unittest.TestCase):
    def test_int_to_cn_boundaries(self):
        cases = {
            1: "一",
            10: "十",
            12: "十二",
            20: "二十",
            22: "二十二",
            100: "一百",
            101: "一百零一",
            110: "一百一十",
            115: "一百一十五",
            1005: "一千零五",
            1079: "一千零七十九",
        }
        for num, expected in cases.items():
            self.assertEqual(int_to_cn(num), expected, num)

    def test_normalize_article_no_arabic_and_sub_article(self):
        self.assertEqual(normalize_article_no("第22条"), "第二十二条")
        self.assertEqual(normalize_article_no("第二十二条"), "第二十二条")
        self.assertEqual(normalize_article_no("第1079条"), "第一千零七十九条")
        self.assertEqual(normalize_article_no("第一千〇七十九条"), "第一千零七十九条")
        self.assertEqual(normalize_article_no("第101条之1"), "第一百零一条之一")


class TestArticleRouter(unittest.TestCase):
    def setUp(self):
        self.router = ArticleRouter.from_chunk_index(_sample_chunks())

    def test_routes_short_alias_and_chinese_article(self):
        hits = self.router.route("专利法第二十二条对授予发明专利的条件是怎么规定的")
        self.assertEqual(hits, ["pat_22"])

    def test_routes_arabic_article_and_thousand_range(self):
        self.assertEqual(self.router.route("民法典第1079条离婚条件是什么"), ["civil_1079"])
        self.assertEqual(self.router.route("刑法第101条之1怎么规定的"), ["crim_101_1"])

    def test_longest_alias_prevents_prefix_hijack(self):
        # 「审计法实施条例」不得被前缀「审计法」截胡
        self.assertEqual(self.router.route("审计法实施条例第三十八条能不能向社会公布"), ["audit_reg_38"])
        self.assertEqual(self.router.route("审计法第四十条关于公布审计结果的规定"), ["audit_40"])

    def test_multi_version_statute_orders_newest_first(self):
        hits = self.router.route("商标法第21条关于驰名商标的规定")
        self.assertEqual(hits, ["tm_new_21", "tm_old_21"])

    def test_respects_allowed_chunk_ids_filter(self):
        hits = self.router.route("商标法第21条", allowed_chunk_ids={"tm_old_21"})
        self.assertEqual(hits, ["tm_old_21"])
        self.assertEqual(self.router.route("专利法第22条", allowed_chunk_ids={"pat_25"}), [])

    def test_no_false_trigger_without_both_statute_and_article(self):
        self.assertEqual(self.router.route("发明专利权的期限是几年"), [])
        self.assertEqual(self.router.route("第二十二条是怎么规定的"), [])
        self.assertEqual(self.router.route("专利法有哪些授予条件"), [])


class TestWeightedRRFWithRouter(unittest.TestCase):
    def test_weighted_rrf_promotes_exact_route_to_top1(self):
        # 即便另一片段在向量路和 BM25 路都排第 1（合计 2/61），精确条号路由（2.5/61）仍稳居第 1
        fused = fuse(
            [["pat_22"], ["pat_25", "other_1"], ["pat_25", "other_2"]],
            rrf_k=60,
            top_k=3,
            weights=[EXACT_ROUTE_WEIGHT, 1.0, 1.0],
        )
        self.assertEqual(fused[0][0], "pat_22")

    def test_hybrid_retriever_integrates_router(self):
        class FakeDense:
            ready = True
            supports_prefilter = True

            def search(self, query, top_k=20, allowed_chunk_ids=None):
                return [("pat_25", 0.91)]

        class FakeBm25:
            ntotal = 2

            def positions_for(self, allowed):
                return [0]

            def search(self, query, top_k=20, allowed_positions=None):
                return [("pat_25", 12.0)]

        router = ArticleRouter.from_chunk_index(_sample_chunks())
        retriever = HybridRetriever(dense=FakeDense(), bm25=FakeBm25(), rrf_k=60, candidate_k=20, router=router)
        hits = retriever.search("专利法第22条规定了什么", top_k=2)
        self.assertEqual([cid for cid, _ in hits], ["pat_22", "pat_25"])
        self.assertEqual(retriever.last_routes["exact"], [("pat_22", 1.0)])


if __name__ == "__main__":
    unittest.main()
