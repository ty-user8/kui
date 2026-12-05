"""按条切分：以法律法规的「第X条」为自然边界切分文本块。

每条（含该条下的全部款、项段落）默认作为一个独立块；单条长度超过 `chunk_size` 时
在条内按窗口与 `overlap` 子切分，且每个子块都继承同一 `article_no` 与 `heading_path`。
不含条号的文档（如若干规定、决定）自动退回固定窗口切分，保证全部语料均可检索。
"""

from __future__ import annotations

from src.parse.anchor import ParagraphMeta, Structure
from src.parse.docx_reader import ParsedDocument
from src.split.fixed import Chunk, split_fixed


def _subsplit_span(
    base: str,
    doc_id: str,
    start: int,
    end: int,
    article_no: str | None,
    heading_path: str,
    chunk_size: int,
    overlap: int,
    seq: int,
) -> list[Chunk]:
    """把 [start, end) 切成一个或多个不超过 `chunk_size` 的块，保留基准偏移。"""
    chunks: list[Chunk] = []
    if end - start <= chunk_size:
        text = base[start:end]
        if text.strip():
            chunks.append(
                Chunk(
                    chunk_id="%s:%05d" % (doc_id, seq),
                    doc_id=doc_id,
                    seq=seq,
                    text=text,
                    char_start=start,
                    char_end=end,
                    article_no=article_no,
                    heading_path=heading_path,
                    n_chars=len(text),
                )
            )
        return chunks

    step = chunk_size - overlap
    pos = start
    while pos < end:
        sub_end = min(pos + chunk_size, end)
        text = base[pos:sub_end]
        if text.strip():
            chunks.append(
                Chunk(
                    chunk_id="%s:%05d" % (doc_id, seq),
                    doc_id=doc_id,
                    seq=seq,
                    text=text,
                    char_start=pos,
                    char_end=sub_end,
                    article_no=article_no,
                    heading_path=heading_path,
                    n_chars=len(text),
                )
            )
            seq += 1
        if sub_end >= end:
            break
        pos += step
    return chunks


def _trim_blank_paragraphs(group: list[ParagraphMeta]) -> list[ParagraphMeta]:
    left = 0
    right = len(group)
    while left < right and not group[left].text.strip():
        left += 1
    while right > left and not group[right - 1].text.strip():
        right -= 1
    return group[left:right]


def split_article(
    parsed: ParsedDocument,
    structure: Structure,
    doc_id: str,
    chunk_size: int,
    overlap: int,
    seq_offset: int = 0,
) -> list[Chunk]:
    """按条款边界切分，返回带精确条号与基准偏移的 chunk 列表。"""
    if chunk_size <= 0:
        raise ValueError("chunk_size 必须为正数")
    if not 0 <= overlap < chunk_size:
        raise ValueError("overlap 应满足 0 <= overlap < chunk_size")
    if not structure.articles:
        return split_fixed(parsed, structure, doc_id, chunk_size, overlap, seq_offset)

    base = parsed.base_text
    paras = structure.paragraphs
    chunks: list[Chunk] = []
    seq = seq_offset

    # 1) 第一条之前的前言/题注（跳过目录副本），避免丢失文档头信息
    first_art_idx = next(i for i, meta in enumerate(paras) if meta.is_article_start)
    preamble = [meta for meta in paras[:first_art_idx] if not meta.is_toc_copy and meta.text.strip()]
    if preamble:
        # 仅取不含目录区的连续题注，避免把整段目录打成高噪块
        toc_start = next((i for i, meta in enumerate(paras[:first_art_idx]) if meta.is_toc_copy), None)
        head_paras = paras[:toc_start] if toc_start is not None else paras[:first_art_idx]
        head_paras = _trim_blank_paragraphs(list(head_paras))
        if head_paras:
            added = _subsplit_span(
                base,
                doc_id,
                head_paras[0].start,
                head_paras[-1].end,
                None,
                head_paras[0].heading_path,
                chunk_size,
                overlap,
                seq,
            )
            chunks.extend(added)
            seq += len(added)

    # 2) 按「第X条」聚合每条的全部段落，遇下一条或新章节标题截止
    idx = first_art_idx
    total = len(paras)
    while idx < total:
        meta = paras[idx]
        if not meta.is_article_start:
            idx += 1
            continue
        group = [meta]
        cursor = idx + 1
        while cursor < total and not paras[cursor].is_article_start and not paras[cursor].is_heading:
            group.append(paras[cursor])
            cursor += 1
        trimmed = _trim_blank_paragraphs(group)
        if trimmed:
            added = _subsplit_span(
                base,
                doc_id,
                trimmed[0].start,
                trimmed[-1].end,
                meta.article_no,
                meta.heading_path,
                chunk_size,
                overlap,
                seq,
            )
            chunks.extend(added)
            seq += len(added)
        idx = cursor

    return chunks
