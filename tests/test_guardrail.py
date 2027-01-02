"""M2 单测：前置置信度与域外管辖拒答门控 + 后置四门禁事实核验（引用、白名单、法名条号回链、数值对齐）。"""

from __future__ import annotations

import os
import pathlib
import unittest
from types import SimpleNamespace

from src.agent import orchestrator, quota
from src.api import service
from src.config import load
from src.generate.guardrail import (
    FLAG_ABSTAIN_JURISDICTION,
    FLAG_ABSTAIN_LOW_CONFIDENCE,
    FLAG_CITATION_INVALID,
    FLAG_CITATION_MISSING,
    FLAG_LAW_BACKLINK_MISMATCH,
    FLAG_NUMERIC_UNVERIFIED,
    check_pre_generation,
    extract_legal_quantities,
    verify_answer,
)


class TestPreGenerationAbstention(unittest.TestCase):
    def test_low_confidence_short_circuits_unless_exact_routed(self):
        low = check_pre_generation("今天北京天气适合洗车吗", dense_top1_score=0.47, has_exact_route=False)
        self.assertTrue(low.abstain)
        self.assertEqual(low.flag, FLAG_ABSTAIN_LOW_CONFIDENCE)
        self.assertIn("不足以回答", low.answer)

        # 有精确条号路由命中时不因向量分偏低而误拒答
        routed = check_pre_generation("水法第2条", dense_top1_score=0.49, has_exact_route=True)
        self.assertFalse(routed.abstain)

        # 正常库内分数放行
        ok = check_pre_generation("发明专利权的期限是几年", dense_top1_score=0.75, has_exact_route=False)
        self.assertFalse(ok.abstain)

    def test_foreign_jurisdiction_blocked_while_sino_foreign_laws_pass(self):
        foreign_queries = (
            "美国发明专利申请的新颖性宽限期是几个月",
            "欧盟GDPR对数据泄露最高罚款比例是多少",
            "日本刑法对盗窃罪的量刑标准是什么",
        )
        for query in foreign_queries:
            decision = check_pre_generation(query, dense_top1_score=0.74, has_exact_route=False)
            self.assertTrue(decision.abstain, query)
            self.assertEqual(decision.flag, FLAG_ABSTAIN_JURISDICTION, query)

        sino_foreign_queries = (
            "外国人到中国申请商标按什么规则办",
            "把在中国完成的发明向外国申请专利之前要办什么手续",
            "在境外洗钱影响到国内，中国法律管不管",
            "外交部审查完引渡请求后怎么处理",
            "给外资企业出台规范性文件有什么要求",
        )
        for query in sino_foreign_queries:
            decision = check_pre_generation(query, dense_top1_score=0.72, has_exact_route=False)
            self.assertFalse(decision.abstain, query)


class TestQuantityNormalizationAndFourGates(unittest.TestCase):
    def setUp(self):
        self.evidence = {
            "c1": {
                "chunk_id": "c1",
                "title": "中华人民共和国专利法",
                "article_no": "第四十二条",
                "text": "第四十二条　发明专利权的期限为二十年，实用新型专利权的期限为十年，外观设计专利权的期限为十五年，均自申请日起计算。",
            },
            "c2": {
                "chunk_id": "c2",
                "title": "专利代理条例",
                "article_no": "第十二条",
                "text": "第十二条　专利代理师首次执业，应当自执业之日起30日内向省、自治区、直辖市人民政府管理专利工作的部门备案。",
            },
            "c3": {
                "chunk_id": "c3",
                "title": "中华人民共和国专利法",
                "article_no": "第六十八条",
                "text": "第六十八条　假冒专利的，可以处违法所得五倍以下的罚款；没有违法所得或者违法所得在五万元以下的，可以处二十五万元以下的罚款。",
            },
        }
        self.allowed = {"c1", "c2", "c3"}

    def test_extract_legal_quantities_normalizes_chinese_and_arabic(self):
        q1 = extract_legal_quantities("期限为二十年，自执业起三十天内备案，处五倍或二十五万元罚款，比例百分之十。")
        q2 = extract_legal_quantities("期限为20年，自执业起30日内备案，处5倍或25万元罚款，比例10%。")
        self.assertEqual(q1, q2)
        self.assertIn("20年", q1)
        self.assertIn("30日", q1)
        self.assertIn("5倍", q1)
        self.assertIn("25万元", q1)
        self.assertIn("10%", q1)

    def test_gate1_missing_citation_and_exemptions(self):
        # 实质法律结论缺引用 -> CITATION_MISSING
        rep = verify_answer("发明专利权的保护期限为二十年，自申请日起计算。", self.allowed, self.evidence)
        self.assertFalse(rep.passed)
        self.assertIn(FLAG_CITATION_MISSING, rep.flags)

        # 合规拒答 -> 豁免通过
        refusal = verify_answer("现有条文不足以回答该问题。", self.allowed, self.evidence)
        self.assertTrue(refusal.passed)
        self.assertTrue(refusal.abstained)
        self.assertEqual(refusal.flags, [])

        # 无条文检索上下文（如 get_stats 回答）-> 豁免通过
        stats_ans = verify_answer("当前语料库共收录 150 篇法规。", set(), {})
        self.assertTrue(stats_ans.passed)
        self.assertEqual(stats_ans.flags, [])

    def test_gate2_invalid_citation(self):
        rep = verify_answer("发明专利权期限为二十年。[c1][c999]", self.allowed, self.evidence)
        self.assertFalse(rep.citation_valid)
        self.assertIn(FLAG_CITATION_INVALID, rep.flags)
        self.assertEqual(rep.invalid_citations, ["c999"])

    def test_gate3_statute_and_article_backlink(self):
        # 简称 + 阿拉伯条号 + 阿拉伯年份均与证据一致 -> 全绿通过
        good = verify_answer("依据《专利法》第42条规定，发明专利权的期限为20年。[c1]", self.allowed, self.evidence)
        self.assertTrue(good.passed)
        self.assertEqual(good.flags, [])

        # 张冠李戴写成《商标法》第三十九条 -> LAW_BACKLINK_MISMATCH
        bad_law = verify_answer("依据《商标法》第三十九条规定，期限为二十年。[c1]", self.allowed, self.evidence)
        self.assertFalse(bad_law.passed)
        self.assertIn(FLAG_LAW_BACKLINK_MISMATCH, bad_law.flags)

    def test_gate4_numeric_tampering_detected(self):
        # 中阿数字与「天/日」等价 -> 通过
        equiv = verify_answer("首次执业应在三十天内备案，假冒专利最高可处5倍或25万元以下罚款。[c2][c3]", self.allowed, self.evidence)
        self.assertTrue(equiv.passed)
        self.assertEqual(equiv.flags, [])

        # 篡改期限与倍数（30日->15日，五倍->十倍）-> NUMERIC_UNVERIFIED
        tampered = verify_answer("首次执业应在15日内备案，假冒专利最高可处十倍罚款。[c2][c3]", self.allowed, self.evidence)
        self.assertFalse(tampered.passed)
        self.assertIn(FLAG_NUMERIC_UNVERIFIED, tampered.flags)
        self.assertTrue(tampered.unverified_numbers)


class TestGuardrailWiringInOrchestratorAndAsk(unittest.TestCase):
    def test_orchestrator_flags_numeric_hallucination(self):
        def fake_dispatch(conf, name, payload):
            if name == "search_laws":
                return {
                    "hits": [
                        {
                            "chunk_id": "c1",
                            "doc_id": "d1",
                            "title": "中华人民共和国专利法",
                            "article_no": "第四十二条",
                            "heading_path": "第五章",
                            "score": 0.85,
                            "path": "fused",
                        }
                    ],
                    "flags": [],
                    "count": 1,
                }
            return {
                "chunk_id": "c1",
                "doc_id": "d1",
                "title": "中华人民共和国专利法",
                "article_no": "第四十二条",
                "heading_path": "第五章",
                "char_start": 0,
                "char_end": 20,
                "text": "第四十二条　发明专利权的期限为二十年。",
                "truncated": False,
                "max_chars": 800,
            }

        responses = [
            SimpleNamespace(
                choices=[
                    SimpleNamespace(
                        message=SimpleNamespace(
                            content="",
                            tool_calls=[
                                SimpleNamespace(
                                    id="call_1",
                                    function=SimpleNamespace(name="search_laws", arguments='{"query":"发明专利期限"}'),
                                )
                            ],
                        )
                    )
                ]
            ),
            SimpleNamespace(
                choices=[SimpleNamespace(message=SimpleNamespace(content="发明专利权的期限为三十年。[c1]", tool_calls=[]))]
            ),
        ]
        idx = {"i": 0}

        def create(**_kw):
            r = responses[idx["i"]]
            idx["i"] += 1
            return r

        client = SimpleNamespace(chat=SimpleNamespace(completions=SimpleNamespace(create=create)))
        conf = SimpleNamespace(
            llm=SimpleNamespace(model_name="fake-model", model_env="RAG_LLM_MODEL", base_url="", base_url_env="RAG_LLM_BASE_URL")
        )
        res = orchestrator.run(conf, "发明专利期限", client=client, dispatch_fn=fake_dispatch, settings=quota.AgentSettings())
        self.assertIn(FLAG_NUMERIC_UNVERIFIED, res["flags"])

    @unittest.skipUnless(
        pathlib.Path("data/rag.db").is_file() and pathlib.Path("data/index/faiss.idx").is_file(),
        "需要本地 data/rag.db 与 data/index",
    )
    def test_service_answer_short_circuits_foreign_jurisdiction_with_zero_llm_calls(self):
        old_db = os.environ.get("RAG_DB_PATH")
        os.environ["RAG_DB_PATH"] = str(pathlib.Path("data") / "rag.db")
        os.environ.setdefault("HF_HOME", ".cache/models")
        try:
            calls = {"n": 0}
            fake_llm = SimpleNamespace(
                chat=SimpleNamespace(
                    completions=SimpleNamespace(
                        create=lambda **_kw: (
                            calls.__setitem__("n", calls["n"] + 1)
                            or SimpleNamespace(choices=[SimpleNamespace(message=SimpleNamespace(content="不应调到"))])
                        )
                    )
                )
            )
            resp = service.answer(load(), "美国发明专利申请的新颖性宽限期是几个月", top_k=3, client=fake_llm)
            self.assertEqual(calls["n"], 0)
            self.assertEqual(resp["reason"], FLAG_ABSTAIN_JURISDICTION)
            self.assertIn(FLAG_ABSTAIN_JURISDICTION, resp["retrieval"]["flags"])
        finally:
            if old_db is None:
                os.environ.pop("RAG_DB_PATH", None)
            else:
                os.environ["RAG_DB_PATH"] = old_db


if __name__ == "__main__":
    unittest.main()
