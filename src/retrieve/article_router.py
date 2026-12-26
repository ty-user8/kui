"""基于入库法规标题自动派生的精确法条号路由器（零人工同义词表）。

只做确定性的结构化定位：
1. 从 `documents.title` 自动派生规范化法规全称与简称（剥离书名号、`中华人民共和国` 前缀及括号修订注记）；
2. 从查询中提取 `<法规别名> + 第X条(之Y)`，支持阿拉伯数字条号（如 `第22条`）向中文数字（`第二十二条`）归一；
3. 采用最长别名优先的非重叠扫描消歧（例如 `审计法实施条例` 不会被前缀 `审计法` 截胡），
   同名多版本法规按 `publish_date` 降序返回；
4. 查询未同时包含已知法规别名与条号时返回空列表，不干预语义与稀疏检索。
"""

from __future__ import annotations

import re
from dataclasses import dataclass

BOOK_MARKS_RE = re.compile(r"[《》〈〉\s]+")
PAREN_SUFFIX_RE = re.compile(r"[（(][^）)]*[）)]\s*$")
PRC_PREFIX = "中华人民共和国"
MIN_ALIAS_CHARS = 3
STATUTE_SUFFIXES = ("法", "典", "条例", "规定", "办法", "规则", "决定", "章程")

ARTICLE_MENTION_RE = re.compile(
    r"第\s*([零〇一二三四五六七八九十百千两0-9]+)\s*条"
    r"(?:\s*之\s*([零〇一二三四五六七八九十百千两0-9]+))?"
)

_CN_DIGITS = "零一二三四五六七八九"
_CN_UNITS = ((1000, "千"), (100, "百"), (10, "十"), (1, ""))


def int_to_cn(value: int) -> str:
    """将 `1..9999` 的正整数转换为中国法律法规条号标准中文数字（如 `12 -> 十二`、`110 -> 一百一十`）。"""
    if value == 0:
        return "零"
    if not 1 <= value <= 9999:
        raise ValueError("条号数字超出支持范围 1..9999：%d" % value)
    parts: list[str] = []
    need_zero = False
    rem = value
    for unit_val, unit_char in _CN_UNITS:
        digit, rem = divmod(rem, unit_val)
        if digit == 0:
            if parts:
                need_zero = True
            continue
        if need_zero:
            parts.append("零")
            need_zero = False
        if unit_val == 10 and digit == 1 and value < 20:
            parts.append(unit_char)
        else:
            parts.append(_CN_DIGITS[digit] + unit_char)
    return "".join(parts)


def _normalize_num_token(token: str) -> str | None:
    clean = (token or "").strip()
    if not clean:
        return None
    if clean.isdigit():
        num = int(clean)
        if not 1 <= num <= 9999:
            return None
        return int_to_cn(num)
    return clean.replace("〇", "零").replace("两", "二")


def normalize_article_no(raw: str) -> str | None:
    """将 `第22条` / `第一千〇七十九条` / `第101条之1` 归一为入库标准条号；无法解析时返回 `None`。"""
    match = ARTICLE_MENTION_RE.search(raw or "")
    if match is None:
        return None
    main_part = _normalize_num_token(match.group(1))
    if not main_part:
        return None
    sub_raw = match.group(2)
    if sub_raw:
        sub_part = _normalize_num_token(sub_raw)
        if not sub_part:
            return None
        return "第%s条之%s" % (main_part, sub_part)
    return "第%s条" % main_part


def _valid_alias(name: str) -> bool:
    if len(name) >= MIN_ALIAS_CHARS:
        return True
    return len(name) == 2 and name.endswith(STATUTE_SUFFIXES)


def derive_title_aliases(title: str) -> list[str]:
    """仅从法规标题自动派生匹配别名（去书名号、去括号尾注、去 `中华人民共和国` 前缀）。"""
    clean = BOOK_MARKS_RE.sub("", (title or "").strip())
    if not _valid_alias(clean):
        return []
    candidates = {clean}
    no_paren = PAREN_SUFFIX_RE.sub("", clean).strip()
    if _valid_alias(no_paren):
        candidates.add(no_paren)
    for item in list(candidates):
        if item.startswith(PRC_PREFIX):
            short = item[len(PRC_PREFIX) :].strip()
            if _valid_alias(short):
                candidates.add(short)
    return sorted(candidates, key=lambda s: (-len(s), s))


@dataclass(frozen=True)
class ArticleRouter:
    """内存级法规别名 + 条号精确路由器。"""

    aliases: tuple[str, ...]
    alias_to_docs: dict[str, tuple[str, ...]]
    article_chunks: dict[tuple[str, str], tuple[str, ...]]

    @classmethod
    def from_chunk_index(cls, chunk_index: dict[str, dict]) -> "ArticleRouter":
        """从 `chunk_id -> chunk元数据` 字典构建路由器。"""
        doc_meta: dict[str, tuple[str, str]] = {}
        grouped_chunks: dict[tuple[str, str], list[tuple[int, str]]] = {}

        for cid, meta in chunk_index.items():
            doc_id = meta.get("doc_id")
            if not doc_id:
                continue
            title = meta.get("title") or ""
            pub = (meta.get("publish_date") or "")[:10]
            if doc_id not in doc_meta and title:
                doc_meta[doc_id] = (title, pub)
            art = (meta.get("article_no") or "").strip()
            if art:
                canon_art = normalize_article_no(art) or art
                seq = int(meta.get("seq") or 0)
                grouped_chunks.setdefault((doc_id, canon_art), []).append((seq, cid))

        alias_docs_map: dict[str, list[tuple[str, str]]] = {}
        for doc_id, (title, pub) in doc_meta.items():
            for alias in derive_title_aliases(title):
                alias_docs_map.setdefault(alias, []).append((pub, doc_id))

        alias_to_docs: dict[str, tuple[str, ...]] = {}
        for alias, pairs in alias_docs_map.items():
            # 同名多版本法规按公布日期降序排列（新版在前，旧版在后）
            ordered = sorted(pairs, key=lambda item: (item[0], item[1]), reverse=True)
            seen: list[str] = []
            for _pub, did in ordered:
                if did not in seen:
                    seen.append(did)
            alias_to_docs[alias] = tuple(seen)

        article_chunks: dict[tuple[str, str], tuple[str, ...]] = {}
        for key, items in grouped_chunks.items():
            items.sort(key=lambda pair: (pair[0], pair[1]))
            article_chunks[key] = tuple(cid for _seq, cid in items)

        sorted_aliases = tuple(sorted(alias_to_docs, key=lambda s: (-len(s), s)))
        return cls(aliases=sorted_aliases, alias_to_docs=alias_to_docs, article_chunks=article_chunks)

    def _scan_aliases(self, text: str) -> list[tuple[int, int, str]]:
        """非重叠最长别名优先扫描，返回按出现起点升序的 `[(start, end, alias)]`。"""
        if not text or not self.aliases:
            return []
        occupied = [False] * len(text)
        found: list[tuple[int, int, str]] = []
        for alias in self.aliases:
            width = len(alias)
            start = text.find(alias)
            while start != -1:
                end = start + width
                if not any(occupied[start:end]):
                    for idx in range(start, end):
                        occupied[idx] = True
                    found.append((start, end, alias))
                start = text.find(alias, start + 1)
        found.sort(key=lambda item: (item[0], -(item[1] - item[0])))
        return found

    def route(self, query: str, allowed_chunk_ids: set[str] | None = None) -> list[str]:
        """提取查询中明确指向的 `(法规, 第X条)` 对应 `chunk_id` 有序列表；未命中返回 `[]`。"""
        clean = BOOK_MARKS_RE.sub("", (query or "").strip())
        if not clean or "条" not in clean:
            return []
        art_matches = list(ARTICLE_MENTION_RE.finditer(clean))
        if not art_matches:
            return []
        alias_spans = self._scan_aliases(clean)
        if not alias_spans:
            return []

        results: list[str] = []
        seen: set[str] = set()
        for match in art_matches:
            canon_art = normalize_article_no(match.group(0))
            if not canon_art:
                continue
            art_start = match.start()
            # 优先绑定出现在条号左侧且距离最近的法规别名；若均在右侧则取最长别名
            left = [item for item in alias_spans if item[1] <= art_start]
            if left:
                chosen_alias = max(left, key=lambda item: (item[1], item[1] - item[0]))[2]
            else:
                chosen_alias = max(alias_spans, key=lambda item: (item[1] - item[0], -item[0]))[2]

            for doc_id in self.alias_to_docs.get(chosen_alias, ()):
                for cid in self.article_chunks.get((doc_id, canon_art), ()):
                    if allowed_chunk_ids is not None and cid not in allowed_chunk_ids:
                        continue
                    if cid not in seen:
                        seen.add(cid)
                        results.append(cid)
        return results
