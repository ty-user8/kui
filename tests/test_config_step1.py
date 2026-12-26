"""配置与 run_id 扩展测试：rerank_backend、use_article_router 与指纹兼容性。"""

from __future__ import annotations

import dataclasses
import pathlib
import tempfile
import unittest

import yaml

from src.cli.eval import build_run_id
from src.config import ConfigError, load


class TestConfigStep1(unittest.TestCase):
    def test_defaults_loaded_from_repo_config(self):
        conf = load()
        self.assertEqual(conf.model.rerank_backend, "auto")
        self.assertEqual(conf.retrieval.rerank_top_n, 10)
        self.assertTrue(conf.retrieval.use_article_router)
        self.assertFalse(conf.retrieval.use_rerank)

    def test_invalid_rerank_backend_rejected(self):
        base = yaml.safe_load(pathlib.Path("config.yaml").read_text(encoding="utf-8"))
        base["model"]["rerank_backend"] = "bogus-engine"
        with tempfile.TemporaryDirectory() as tmp:
            cfg_path = pathlib.Path(tmp) / "config.yaml"
            cfg_path.write_text(yaml.safe_dump(base, allow_unicode=True), encoding="utf-8")
            with self.assertRaises(ConfigError):
                load(cfg_path)

    def test_run_id_tracks_router_and_rerank_flags(self):
        conf = load()
        no_router = dataclasses.replace(
            conf,
            retrieval=dataclasses.replace(conf.retrieval, use_article_router=False, use_rerank=False),
        )
        with_router = dataclasses.replace(
            conf,
            retrieval=dataclasses.replace(conf.retrieval, use_article_router=True, use_rerank=False),
        )
        with_rerank = dataclasses.replace(
            conf,
            retrieval=dataclasses.replace(conf.retrieval, use_article_router=True, use_rerank=True, rerank_top_n=10),
        )

        rid_plain, _, cfg_plain = build_run_id(no_router, "cases123", "corp456", 150)
        rid_router, _, cfg_router = build_run_id(with_router, "cases123", "corp456", 150)
        rid_rerank, _, cfg_rerank = build_run_id(with_rerank, "cases123", "corp456", 150)

        self.assertNotIn(";router=", cfg_plain)
        self.assertIn(";router=1", cfg_router)
        self.assertIn(";rerank=1/topn=10", cfg_rerank)
        self.assertNotEqual(rid_plain, rid_router)
        self.assertNotEqual(rid_router, rid_rerank)


if __name__ == "__main__":
    unittest.main()
