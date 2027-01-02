"""法务防幻觉与拒答护栏：前置置信度/管辖域短路门控 + 后置四门禁事实核验。

设计边界：
- 全程纯规则与中阿数字确定性归一计算，0 次 LLM 调用、0 额外模型权重；
- 前置门控（`check_pre_generation`）：拦截明显的域外本国法提问（豁免涉外中国法）与低向量置信度无关问题；
- 后置四门禁（`verify_answer`）：
  1. `CITATION_MISSING`：实质性条文作答未附任何 `[chunk_id]`；
  2. `CITATION_INVALID`：引用 ID 越出本次允许集合；
  3. `LAW_BACKLINK_MISMATCH`：正文点名的《法规名》或「第X条」未出现在证据上下文中；
  4. `NUMERIC_UNVERIFIED`：正文断言的年限/天数/月数/倍数/金额/比例（中阿数字双向归一后）未获证据原文支撑。
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field

from src.generate import citation
from src.retrieve.article_router import (
    ARTICLE_MENTION_RE,
    BOOK_MARKS_RE,
    STATUTE_SUFFIXES,
    derive_title_aliases,
    normalize_article_no,
)

DEFAULT_MIN_DENSE_SCORE = 0.55

FLAG_ABSTAIN_LOW_CONFIDENCE = "ABSTAIN_LOW_CONFIDENCE"
FLAG_ABSTAIN_JURISDICTION = "ABSTAIN_OUT_OF_JURISDICTION"
FLAG_CITATION_MISSING = "CITATION_MISSING"
FLAG_CITATION_INVALID = "CITATION_INVALID"
FLAG_LAW_BACKLINK_MISMATCH = "LAW_BACKLINK_MISMATCH"
FLAG_NUMERIC_UNVERIFIED = "NUMERIC_UNVERIFIED"

ABSTAIN_LOW_CONFIDENCE_ANSWER = "现有条文不足以回答：当前语料库未检索到与该问题匹配度足够的法律法规依据。"
ABSTAIN_JURISDICTION_ANSWER = "现有条文不足以回答：当前语料库仅收录中国法律法规，不包含外国或域外本国法律条文。"

_FOREIGN_MARKERS = (
    "美国",
    "欧盟",
    "英国",
    "日本",
    "德国",
    "法国",
    "韩国",
    "加拿大",
    "澳大利亚",
    "新加坡",
    "俄罗斯",
    "印度",
    "加州",
    "纽约州",
)
_FOREIGN_STATUTE_TOKENS = ("GDPR", "DMCA", "CCPA", "HIPAA", "USC")
_FOREIGN_LEGAL_TOPICS = ("法", "律", "专利", "商标", "刑", "税", "诉讼", "罚款", "量刑", "宽限期", "判例", "合规", "条例")

# 涉外中国法豁免词：命中任一词说明问题询问的是中国法对涉外主体的管辖，绝不误判为域外法
_SINO_CONNECTION_MARKERS = (
    "中国",
    "我国",
    "中华人民共和国",
    "境内",
    "国内",
    "向外国",
    "到中国",
    "来华",
    "在华",
    "外商",
    "外资",
    "跨境",
    "引渡",
    "出入境",
    "进境",
    "出境",
    "海关",
    "驻外",
    "运回国",
)

_REFUSAL_PHRASES = (
    "不足以回答",
    "未检索到",
    "无法得出",
    "无法回答",
    "不在当前语料",
    "暂无相关条文",
    "没有相关条文",
    "未包含",
)

_BOOK_TITLE_RE = re.compile(r"《([^》]{2,40})》")
_STRUCTURAL_NO_RE = re.compile(r"第\s*[零〇一二三四五六七八九十百千两0-9]+\s*[条章节款项编目](?:\s*之\s*[零〇一二三四五六七八九十百千两0-9]+)?")
_ISO_DATE_RE = re.compile(r"(?:19|20)\d{2}\s*[-年/.]\s*\d{1,2}(?:\s*[-月/.]\s*\d{1,2}\s*日?)?|(?:19|20)\d{2}\s*年")
_PERCENT_CN_RE = re.compile(r"百分之([零〇一二三四五六七八九十百千两0-9]+(?:\.[0-9]+)?)")
_QUANTITY_RE = re.compile(
    r"([零〇一二三四五六七八九十百千两0-9]+(?:\.[0-9]+)?)\s*(万元|亿元|千元|元|个月|月|年|工作日|日|天|小时|倍|%)"
)

_CN_VAL = {"零": 0, "〇": 0, "一": 1, "二": 2, "两": 2, "三": 3, "四": 4, "五": 5, "六": 6, "七": 7, "八": 8, "九": 9}
_CN_UNIT = {"十": 10, "百": 100, "千": 1000, "万": 10000}


@dataclass(frozen=True)
class PreCheckDecision:
    abstain: bool
    flag: str | None = None
    answer: str = ""


@dataclass
class GuardrailReport:
    passed: bool
    abstained: bool
    citations: list[str] = field(default_factory=list)
    citation_valid: bool = True
    invalid_citations: list[str] = field(default_factory=list)
    unverified_laws: list[str] = field(default_factory=list)
    unverified_articles: list[str] = field(default_factory=list)
    unverified_numbers: list[str] = field(default_factory=list)
    flags: list[str] = field(default_factory=list)


def is_foreign_only_query(query: str) -> bool:
    """识别纯外国/域外本国法律提问；凡带涉华连接因素（如外商投资、引渡、向外国申请）一律返回 False。"""
    text = (query or "").strip()
    if not text:
        return False
    if any(marker in text for marker in _SINO_CONNECTION_MARKERS):
        return False
    upper = text.upper()
    if any(tok in upper for tok in _FOREIGN_STATUTE_TOKENS):
        return True
    if any(country in text for country in _FOREIGN_MARKERS) and any(topic in text for topic in _FOREIGN_LEGAL_TOPICS):
        return True
    return False


def check_pre_generation(
    query: str,
    *,
    dense_top1_score: float | None = None,
    has_exact_route: bool = False,
    min_dense_score: float = DEFAULT_MIN_DENSE_SCORE,
) -> PreCheckDecision:
    """生成前门控：命中域外法或低向量置信度时直接短路拒答。"""
    if is_foreign_only_query(query):
        return PreCheckDecision(abstain=True, flag=FLAG_ABSTAIN_JURISDICTION, answer=ABSTAIN_JURISDICTION_ANSWER)
    if (
        not has_exact_route
        and dense_top1_score is not None
        and min_dense_score > 0.0
        and float(dense_top1_score) < float(min_dense_score)
    ):
        return PreCheckDecision(abstain=True, flag=FLAG_ABSTAIN_LOW_CONFIDENCE, answer=ABSTAIN_LOW_CONFIDENCE_ANSWER)
    return PreCheckDecision(abstain=False)


def _parse_number_str(raw: str) -> str | None:
    """把中文或阿拉伯数字字符串转为规范数值串（如 `二十 -> 20`、`30 -> 30`、`1.5 -> 1.5`）。"""
    s = (raw or "").strip()
    if not s:
        return None
    try:
        val = float(s)
        return str(int(val)) if val.is_integer() else str(val)
    except ValueError:
        pass

    if "点" in s:
        left, right = s.split("点", 1)
        int_part = _parse_cn_int(left)
        if int_part is None:
            return None
        frac = "".join(str(_CN_VAL.get(ch, "")) for ch in right)
        return f"{int_part}.{frac}" if frac else str(int_part)

    parsed = _parse_cn_int(s)
    return str(parsed) if parsed is not None else None


def _parse_cn_int(s: str) -> int | None:
    if not s:
        return None
    if all(ch in _CN_VAL for ch in s) and len(s) > 1:
        # 纯数字串如「二零二」
        out = 0
        for ch in s:
            out = out * 10 + _CN_VAL[ch]
        return out

    total = 0
    section = 0
    current = 0
    has_any = False
    for ch in s:
        if ch in _CN_VAL:
            current = _CN_VAL[ch]
            has_any = True
        elif ch in _CN_UNIT:
            unit = _CN_UNIT[ch]
            has_any = True
            if unit == 10000:
                section = (section + (current or 1)) * unit
                total += section
                section = 0
                current = 0
            else:
                factor = current if current != 0 or s.startswith("零") else 1
                if current == 0 and ch == "十":
                    factor = 1
                section += factor * unit
                current = 0
        else:
            return None
    return (total + section + current) if has_any else None


def _normalize_unit(num_str: str, unit: str) -> str:
    if unit == "天":
        unit = "日"
    elif unit == "个月":
        unit = "个月"
    # 统一「50000元」与「5万元」的等价表示：整万金额折算为万元可提高跨表述对齐率，非整万保持原样
    if unit == "元" and num_str.isdigit():
        val = int(num_str)
        if val >= 10000 and val % 10000 == 0:
            return f"{val // 10000}万元"
    if unit == "千元" and num_str.isdigit():
        return f"{int(num_str) * 1000}元"
    return f"{num_str}{unit}"


def extract_legal_quantities(text: str) -> set[str]:
    """抽取文本中的法定数量/期限/金额/倍数/比例并做中阿数字与同义单位规范化。"""
    if not text:
        return set()
    cleaned = citation.CITATION_RE.sub(" ", text)
    cleaned = _ISO_DATE_RE.sub(" ", cleaned)
    cleaned = _STRUCTURAL_NO_RE.sub(" ", cleaned)

    quantities: set[str] = set()
    for match in _PERCENT_CN_RE.finditer(cleaned):
        num = _parse_number_str(match.group(1))
        if num is not None:
            quantities.add(f"{num}%")

    for match in _QUANTITY_RE.finditer(cleaned):
        num = _parse_number_str(match.group(1))
        unit = match.group(2)
        if num is not None:
            quantities.add(_normalize_unit(num, unit))
    return quantities


def is_refusal_answer(answer: str) -> bool:
    text = (answer or "").strip()
    return any(phrase in text for phrase in _REFUSAL_PHRASES)


def verify_answer(
    answer: str,
    allowed_ids: set[str] | list[str],
    evidence_chunks: dict[str, dict] | None = None,
) -> GuardrailReport:
    """对模型输出执行四门禁核验；无检索证据上下文（如统计工具）或合规拒答时自动豁免。"""
    text = (answer or "").strip()
    allowed_set = set(allowed_ids or ())
    cit_check = citation.validate(text, allowed_set)
    citations = cit_check["citations"]
    invalid_citations = cit_check["invalid"]
    citation_valid = cit_check["valid"]

    if not text or is_refusal_answer(text):
        flags = [FLAG_CITATION_INVALID] if not citation_valid else []
        return GuardrailReport(
            passed=citation_valid,
            abstained=bool(text),
            citations=citations,
            citation_valid=citation_valid,
            invalid_citations=invalid_citations,
            flags=flags,
        )

    flags: list[str] = []
    if not citation_valid:
        flags.append(FLAG_CITATION_INVALID)

    # 未触发条文检索（如仅调用 get_stats / filter_metadata）时不做条文引用与原文数值对齐门禁
    if not allowed_set:
        return GuardrailReport(
            passed=not flags,
            abstained=False,
            citations=citations,
            citation_valid=citation_valid,
            invalid_citations=invalid_citations,
            flags=flags,
        )

    body_without_cits = citation.CITATION_RE.sub("", text).strip()
    # Gate 1: 非空引用门禁（忽略极短确认桩文本）
    if not citations and len(body_without_cits) >= 6:
        flags.append(FLAG_CITATION_MISSING)

    evidence = evidence_chunks or {}
    if not evidence:
        return GuardrailReport(
            passed=not flags,
            abstained=False,
            citations=citations,
            citation_valid=citation_valid,
            invalid_citations=invalid_citations,
            flags=flags,
        )

    # 优先对齐答案显式引用的有效片段；若未标有效引用则对齐本轮全部允许证据片段
    valid_cited_ids = [cid for cid in citations if cid in evidence]
    active_chunks = [evidence[cid] for cid in valid_cited_ids] or [
        evidence[cid] for cid in allowed_set if cid in evidence
    ]

    # Gate 3: 法名与条号回链门禁
    allowed_law_aliases: set[str] = set()
    allowed_articles: set[str] = set()
    for item in active_chunks:
        title = item.get("title") or ""
        for alias in derive_title_aliases(title):
            allowed_law_aliases.add(alias)
        art = item.get("article_no") or ""
        if art:
            allowed_articles.add(normalize_article_no(art) or art)
        chunk_text = item.get("text") or ""
        for book_match in _BOOK_TITLE_RE.finditer(chunk_text):
            for alias in derive_title_aliases(book_match.group(1)):
                allowed_law_aliases.add(alias)
        for art_match in ARTICLE_MENTION_RE.finditer(chunk_text):
            canon = normalize_article_no(art_match.group(0))
            if canon:
                allowed_articles.add(canon)

    unverified_laws: list[str] = []
    if allowed_law_aliases:
        for book_match in _BOOK_TITLE_RE.finditer(body_without_cits):
            mentioned = BOOK_MARKS_RE.sub("", book_match.group(1).strip())
            if not mentioned.endswith(STATUTE_SUFFIXES):
                continue
            mentioned_aliases = set(derive_title_aliases(mentioned)) | {mentioned}
            if not (mentioned_aliases & allowed_law_aliases):
                unverified_laws.append(mentioned)

    unverified_articles: list[str] = []
    if allowed_articles:
        for art_match in ARTICLE_MENTION_RE.finditer(body_without_cits):
            canon = normalize_article_no(art_match.group(0))
            if canon and canon not in allowed_articles:
                unverified_articles.append(canon)

    if unverified_laws or unverified_articles:
        flags.append(FLAG_LAW_BACKLINK_MISMATCH)

    # Gate 4: 法定数量/期限/倍数/金额反向原文对齐
    evidence_quantities: set[str] = set()
    for item in active_chunks:
        evidence_quantities |= extract_legal_quantities(item.get("text") or "")

    answer_quantities = extract_legal_quantities(body_without_cits)
    unverified_numbers = sorted(q for q in answer_quantities if q not in evidence_quantities)
    if unverified_numbers:
        flags.append(FLAG_NUMERIC_UNVERIFIED)

    return GuardrailReport(
        passed=not flags,
        abstained=False,
        citations=citations,
        citation_valid=citation_valid,
        invalid_citations=invalid_citations,
        unverified_laws=unverified_laws,
        unverified_articles=unverified_articles,
        unverified_numbers=unverified_numbers,
        flags=flags,
    )
