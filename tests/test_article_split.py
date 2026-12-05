"""条号继承与按条切分的单元测试。"""

from __future__ import annotations

import hashlib
import pathlib
import unittest

from src.parse.anchor import build_structure
from src.parse.docx_reader import ParagraphSpan, ParsedDocument
from src.split.article import split_article
from src.split.fixed import split_fixed


def _make_doc(paragraphs: list[tuple[str, str]]) -> ParsedDocument:
    spans = []
    cursor = 0
    texts = []
    for index, (text, style) in enumerate(paragraphs):
        spans.append(ParagraphSpan(index=index, start=cursor, end=cursor + len(text), text=text, style_name=style))
        texts.append(text)
        cursor += len(text) + 1
    base = "\n".join(texts)
    return ParsedDocument(
        path=pathlib.Path("demo.docx"),
        file_name="demo.docx",
        base_text=base,
        paragraphs=tuple(spans),
        text_sha256=hashlib.sha256(base.encode("utf-8")).hexdigest(),
        tables_count=0,
        non_text_count=0,
        para_chars=sum(len(t) for t in texts),
        sep_chars=max(0, len(texts) - 1),
        table_chars=0,
        chars_total=len(base),
        excluded_chars=0,
    )


class TestArticleInheritance(unittest.TestCase):
    def test_continuation_paragraphs_inherit_article_no_and_heading_resets(self):
        parsed = _make_doc(
            [
                ("示例法", "Normal"),
                ("第一章　总则", "Heading 1"),
                ("第一条　第一款正文。", "Normal"),
                ("第二款续段内容，不带条号前缀。", "Normal"),
                ("（一）第一项内容。", "Normal"),
                ("第二章　分则", "Heading 1"),
                ("第二条　分则条款。", "Normal"),
            ]
        )
        struct = build_structure(parsed)
        self.assertIsNone(struct.paragraphs[0].article_no)
        self.assertIsNone(struct.paragraphs[1].article_no)
        self.assertEqual(struct.paragraphs[2].article_no, "第一条")
        self.assertTrue(struct.paragraphs[2].is_article_start)
        self.assertEqual(struct.paragraphs[3].article_no, "第一条")
        self.assertFalse(struct.paragraphs[3].is_article_start)
        self.assertEqual(struct.paragraphs[4].article_no, "第一条")
        self.assertIsNone(struct.paragraphs[5].article_no)
        self.assertEqual(struct.paragraphs[6].article_no, "第二条")
        self.assertTrue(struct.paragraphs[6].is_article_start)
        # structure.articles 仍精确指向条款首段，保障锚点逐字校验兼容
        span = struct.article_span("第一条")
        self.assertEqual(parsed.slice(span[0], span[1]), "第一条　第一款正文。")

    def test_fixed_split_recovers_article_no_from_continuation_or_heading(self):
        parsed = _make_doc(
            [
                ("第一章　总则", "Heading 1"),
                ("第一条　" + "甲" * 40, "Normal"),
                ("第二款续段：" + "乙" * 60, "Normal"),
            ]
        )
        struct = build_structure(parsed)
        chunks = split_fixed(parsed, struct, "d1", chunk_size=50, overlap=10)
        self.assertTrue(chunks)
        self.assertTrue(all(chunk.article_no == "第一条" for chunk in chunks))


class TestArticleSplit(unittest.TestCase):
    def test_splits_cleanly_by_article_boundaries(self):
        parsed = _make_doc(
            [
                ("示例法", "Normal"),
                ("第一章　总则", "Heading 1"),
                ("第一条　第一款正文。", "Normal"),
                ("第二款续段。", "Normal"),
                ("第二条　独立条文。", "Normal"),
            ]
        )
        struct = build_structure(parsed)
        chunks = split_article(parsed, struct, "d1", chunk_size=512, overlap=64)
        article_chunks = [c for c in chunks if c.article_no is not None]
        self.assertEqual([c.article_no for c in article_chunks], ["第一条", "第二条"])
        self.assertIn("第二款续段。", article_chunks[0].text)
        self.assertNotIn("第二条", article_chunks[0].text)
        for chunk in chunks:
            self.assertEqual(parsed.slice(chunk.char_start, chunk.char_end), chunk.text)

    def test_long_article_subsplits_and_keeps_article_no(self):
        parsed = _make_doc(
            [
                ("第一章　总则", "Heading 1"),
                ("第一条　" + "长" * 120, "Normal"),
            ]
        )
        struct = build_structure(parsed)
        chunks = split_article(parsed, struct, "d1", chunk_size=60, overlap=10)
        article_chunks = [c for c in chunks if c.article_no == "第一条"]
        self.assertGreaterEqual(len(article_chunks), 2)
        for chunk in article_chunks:
            self.assertEqual(chunk.article_no, "第一条")
            self.assertEqual(parsed.slice(chunk.char_start, chunk.char_end), chunk.text)

    def test_no_article_doc_falls_back_to_fixed(self):
        parsed = _make_doc([("若干规定", "Normal"), ("本规定第一段正文内容。", "Normal")])
        struct = build_structure(parsed)
        chunks = split_article(parsed, struct, "d2", chunk_size=512, overlap=64)
        self.assertEqual(len(chunks), 1)
        self.assertIsNone(chunks[0].article_no)
        self.assertEqual(parsed.slice(chunks[0].char_start, chunks[0].char_end), chunks[0].text)


class TestBm25IndexText(unittest.TestCase):
    def test_compose_avoids_duplicate_article_prefix(self):
        from src.index.bm25_index import compose_index_text

        first_chunk = compose_index_text("第四十二条　发明专利权的期限为二十年。", "中华人民共和国专利法", "第四十二条")
        self.assertEqual(first_chunk.count("第四十二条"), 1)
        self.assertTrue(first_chunk.startswith("中华人民共和国专利法 "))

        cont_chunk = compose_index_text("第二款续段内容。", "中华人民共和国专利法", "第四十二条")
        self.assertEqual(cont_chunk, "中华人民共和国专利法 第四十二条 第二款续段内容。")


if __name__ == "__main__":
    unittest.main()
