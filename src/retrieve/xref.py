"""内存级法条交叉引用邻接图：抽取条内自引用与跨法显式引用，支持预算受控的 1-Hop 证据展开。

支持两类法条引用写法：
1. 同法内引用（含顿号/连词并列多条号）：`本法第X条`、`本条例第三十六条、第三十八条`；
2. 跨法显式引用：`《中华人民共和国审计法》第四十条`（复用 `ArticleRouter` 定位最新公布版的对应片段）。
"""

from __future__ import annotations

import re
from dataclasses import dataclass

from src.retrieve.article_router import ARTICLE_MENTION_RE, BOOK_MARKS_RE, ArticleRouter, normalize_article_no

_SINGLE_ART_PAT = r"第\s*[零〇一二三四五六七八九十百千两0-9]+\s*条(?:\s*之\s*[零〇一二三四五六七八九十百千两0-9]+)?"
_CHAIN_ART_PAT = _SINGLE_ART_PAT + r"(?:\s*(?:、|和|及|与|或者|或)\s*" + _SINGLE_ART_PAT + r")*"

SELF_REF_CHAIN_RE = re.compile(r"本(?:法|条例|规定|办法|决定|规则)\s*(" + _CHAIN_ART_PAT + r")")
EXT_REF_CHAIN_RE = re.compile(r"《([^》]{2,40})》\s*(" + _CHAIN_ART_PAT + r")")


@dataclass(frozen=True)
class CrossRefGraph:
    """只读法条引用有向图：`chunk_id -> 被引用的目标 chunk_id 元组`（无自环、保序去重）。"""

    edges: dict[str, tuple[str, ...]]

    @property
    def edge_count(self) -> int:
        return len(self.edges)

    def targets_of(self, chunk_id: str) -> tuple[str, ...]:
        return self.edges.get(chunk_id, ())

    def expand_1hop(self, seed_chunk_ids: list[str], max_extra: int = 2) -> list[str]:
        """按主命中顺序收集未出现在 `seed_chunk_ids` 内的 1-Hop 被引用条文，封顶 `max_extra` 条。"""
        if max_extra <= 0 or not seed_chunk_ids:
            return []
        excluded = set(seed_chunk_ids)
        added: list[str] = []
        for seed_id in seed_chunk_ids:
            for dst_id in self.edges.get(seed_id, ()):
                if dst_id in excluded:
                    continue
                excluded.add(dst_id)
                added.append(dst_id)
                if len(added) >= max_extra:
                    return added
        return added

    @classmethod
    def build(
        cls,
        chunk_index: dict[str, dict],
        texts: dict[str, str],
        router: ArticleRouter | None = None,
    ) -> "CrossRefGraph":
        active_router = router or ArticleRouter.from_chunk_index(chunk_index)
        edges: dict[str, tuple[str, ...]] = {}

        for src_id, text in texts.items():
            if not text or "条" not in text:
                continue
            meta = chunk_index.get(src_id)
            if not meta:
                continue
            src_doc_id = meta.get("doc_id")
            if not src_doc_id:
                continue

            targets: list[str] = []
            seen: set[str] = {src_id}  # 预置自身 id，排除自环

            # 1) 同法内引用（如「本法第三十六条、第三十八条」）
            for match in SELF_REF_CHAIN_RE.finditer(text):
                chain_str = match.group(1)
                for art_match in ARTICLE_MENTION_RE.finditer(chain_str):
                    canon_art = normalize_article_no(art_match.group(0))
                    if not canon_art:
                        continue
                    for dst_id in active_router.article_chunks.get((src_doc_id, canon_art), ()):
                        if dst_id not in seen:
                            seen.add(dst_id)
                            targets.append(dst_id)

            # 2) 跨法显式引用（如「《中华人民共和国审计法》第四十条」）
            for match in EXT_REF_CHAIN_RE.finditer(text):
                law_name = BOOK_MARKS_RE.sub("", match.group(1).strip())
                chain_str = match.group(2)
                doc_ids = active_router.alias_to_docs.get(law_name)
                if not doc_ids:
                    spans = active_router._scan_aliases(law_name)
                    doc_ids = active_router.alias_to_docs.get(spans[0][2], ()) if spans else ()
                if not doc_ids:
                    continue
                target_doc_id = doc_ids[0]  # 同名多版本默认指向最新公布版
                for art_match in ARTICLE_MENTION_RE.finditer(chain_str):
                    canon_art = normalize_article_no(art_match.group(0))
                    if not canon_art:
                        continue
                    for dst_id in active_router.article_chunks.get((target_doc_id, canon_art), ()):
                        if dst_id not in seen:
                            seen.add(dst_id)
                            targets.append(dst_id)

            if targets:
                edges[src_id] = tuple(targets)

        return cls(edges=edges)
