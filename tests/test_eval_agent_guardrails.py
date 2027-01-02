"""M4 单测：60 条 Agent 与护栏分层确定性评测集（多轮抗污染、1-Hop 引用与时效、前置拒答、后置四门禁）。"""

from __future__ import annotations

import os
import pathlib
import unittest

from scripts.eval_agent_guardrails import CASE_FILE, evaluate_suite
from src.config import load


class TestAgentGuardrailEvalSuite(unittest.TestCase):
    def setUp(self):
        self._old_db = os.environ.get("RAG_DB_PATH")
        if pathlib.Path("data/rag.db").is_file():
            os.environ["RAG_DB_PATH"] = str(pathlib.Path("data") / "rag.db")
        os.environ.setdefault("HF_HOME", ".cache/models")

    def tearDown(self):
        if self._old_db is None:
            os.environ.pop("RAG_DB_PATH", None)
        else:
            os.environ["RAG_DB_PATH"] = self._old_db

    def test_sixty_case_suite_structure_and_full_pass(self):
        self.assertTrue(CASE_FILE.is_file(), f"缺少评测集文件：{CASE_FILE}")
        conf = load() if pathlib.Path("data/rag.db").is_file() else None
        report = evaluate_suite(conf)
        self.assertEqual(report["total_cases"], 60)
        for category in ("memory_rewrite", "xref_and_validity", "pre_abstention", "post_four_gates"):
            self.assertEqual(report["by_category"][category]["total"], 15, category)
            self.assertEqual(
                report["by_category"][category]["passed"],
                15,
                f"{category} 存在失败用例：{report['failures']}",
            )
        self.assertEqual(report["passed_cases"], 60, report["failures"])
        self.assertEqual(report["pass_rate"], 1.0)


if __name__ == "__main__":
    unittest.main()
