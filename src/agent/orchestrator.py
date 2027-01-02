"""问答 Agent 编排：确定性两轮状态机（不做开放式多轮 ReAct）。

执行流程：

```
query → 规则式改写 → 第 1 轮 LLM(tools, tool_choice=auto)
      → 有 tool_calls：白名单与参数校验后串行执行 → 回填结果
      → 自动取证：对本次 search_laws 命中取正文，并入第 2 轮上下文
      → 第 2 轮 LLM(不挂 tools) → 最终答案 → 引用校验
```

核心约束：

- **两轮上限**：第 2 轮不提供工具定义；若仍输出工具调用，记 `TURN_LIMIT_HIT` 且不进入第 3 轮。
- **工具数上限**：每轮最多执行 `max_tool_calls_per_turn` 个工具，超出丢弃并记 `TOOL_CALLS_TRUNCATED`。
- **非法参数不重试**：参数校验失败直接将结构化错误作为工具结果回填，记 `TOOL_ARGS_INVALID`。
- **确定性取证**：`search_laws` 返回元数据，正文由编排层自动调用 `get_anchor_text` 取回
  （最多 5 条，单条受 `max_tool_chars` 截断），不增加额外模型调用。
- **评测隔离**：检索走 `tools.search_laws`（`write_trace=False`），不写 `traces`、`runs` 与 `metrics.json`。
"""

from __future__ import annotations

import json
import time
from types import SimpleNamespace

from src.agent import schema, tools
from src.agent.quota import AgentSettings, Quota, QuotaExceeded
from src.generate import citation, guardrail
from src.generate.ask import resolve_model
from src.retrieve import registry
from src.retrieve.executor import LLM_EXECUTOR, BulkheadBusyError
from src.retrieve.validity import (
    FLAG_VERSION_AMENDED,
    FLAG_VERSION_NOT_YET_EFFECTIVE,
    STATUS_AMENDED,
    STATUS_NOT_YET_EFFECTIVE,
)

PROMPT_VERSION = "ask.agent.v1"

AGENT_SYSTEM_PROMPT = """你是法律法规检索助手。只能依据工具结果与系统附带的正文作答，禁止凭记忆补条款。

工具使用规则：
1. 需要条文时调用 search_laws，**同一 query 只查一次**；命中片段的正文由系统自动附在下一轮上下文里，
   不要再尝试二次取证，也不要重复检索同一 query。
   问"哪些法规/某机关/某时间段"这类枚举用 filter_metadata；问规模用 get_stats。
2. **必须通过接口提供的 function calling 发起调用**（即返回 tool_calls）；严禁把工具调用写成正文，
   正文里出现 <｜｜DSML｜｜>、<invoke>、<parameter> 之类标记一律视为错误。
3. 最多两轮：第一轮取证，第二轮只出答案，不要再请求工具。
4. 答案用中文，结论在前；每个事实后面用 [chunk_id] 标注依据，chunk_id 必须来自工具结果或系统附带的正文。
5. 正文没覆盖到结论时，直接说"现有条文不足以回答"，不要编造。"""

FLAG_NO_TOOL = "NO_TOOL"
FLAG_TOOL_CALLS_TRUNCATED = "TOOL_CALLS_TRUNCATED"
FLAG_TURN_LIMIT_HIT = "TURN_LIMIT_HIT"
FLAG_AGENT_TIMEOUT = "AGENT_TIMEOUT"
FLAG_TOOL_ARGS_INVALID = "TOOL_ARGS_INVALID"
FLAG_CITATION_INVALID = "CITATION_INVALID"
FINAL_ROUND_NUDGE = (
    "现在只输出最终中文答案：结论在前，用 [chunk_id] 标注依据。"
    "禁止输出任何工具调用或标记（<｜｜DSML｜｜>、<invoke>、<parameter> 等一律不要出现）。"
)

FLAG_TOOL_CALL_IN_CONTENT = "TOOL_CALL_IN_CONTENT"

# 自动取证上限：与检索默认 top-k 一致；再多对作答无益，token 线性增长
AUTO_ANCHOR_LIMIT = 5
AUTO_ANCHOR_HEADER = "以下是本次检索命中片段的正文（系统自动取证，每个片段已截断至 {max_chars} 字）："

# 常见于模型将工具调用误输出到正文中的标记（例如 DeepSeek DSML 格式）
_TOOL_MARKUP_MARKERS = ("<｜｜DSML｜｜", "<|DSML|>", "<invoke", "<parameter")


class AgentError(RuntimeError):
    """编排层的结构化错误（入参非法、配额拒绝等）。"""

    def __init__(self, code: str, message: str, detail: dict | None = None) -> None:
        super().__init__(message)
        self.code = code
        self.message = message
        self.detail = detail or {}


def tool_payload() -> list[dict]:
    """转换为 chat.completions API 要求的格式：`{"type": "function", "function": {...}}`。

    `TOOL_SCHEMAS` 为扁平结构（name/description/parameters），直接传入会触发 422 校验错误。
    """
    return [{"type": "function", "function": item} for item in schema.TOOL_SCHEMAS]


def _call_model(
    client, model: str, messages: list[dict], tool_choice: str | None, timeout: float
) -> object:
    """发起一次模型调用；`tool_choice=None` 表示不传递工具定义（末轮仅生成最终答案）。

    末轮若保留 `tools` 列表且仅设 `tool_choice="none"`，部分模型仍会在正文中输出工具调用标记，
    因此末轮直接移除 `tools` 字段。
    """
    kwargs = {"model": model, "messages": messages, "timeout": timeout}
    if tool_choice is not None:
        kwargs["tools"] = tool_payload()
        kwargs["tool_choice"] = tool_choice
    return client.chat.completions.create(**kwargs)


class _StreamTimeout(TimeoutError):
    """流式生成超过总时限；带上已产出的部分，便于保留半截答案。"""

    def __init__(self, partial: str) -> None:
        super().__init__("stream timeout")
        self.partial = partial


def _delta_text(event) -> str:
    choices = getattr(event, "choices", None) or []
    if not choices:
        return ""
    delta = getattr(choices[0], "delta", None)
    if delta is None:
        return ""
    return getattr(delta, "content", "") or ""


def _call_model_stream(client, model: str, messages: list[dict], timeout: float, on_token, deadline: float):
    """末轮流式生成：逐块回调 `on_token`，累积成与非流式一致的响应对象。

    超时按总时限判定（`deadline`），抛 `_StreamTimeout` 并带出已产出的文本。
    """
    stream = client.chat.completions.create(model=model, messages=messages, timeout=timeout, stream=True)
    parts: list[str] = []
    for event in stream:
        text = _delta_text(event)
        if text:
            parts.append(text)
            on_token(text)
        if time.monotonic() > deadline:
            raise _StreamTimeout("".join(parts))
    content = "".join(parts)
    return SimpleNamespace(choices=[SimpleNamespace(message=SimpleNamespace(content=content, tool_calls=[]))])


def _collect_refs(result: dict, refs: dict[str, dict]) -> None:
    """把命中片段的可读定位（标题 / 条号）记下来，供展示层把 [chunk_id] 换成人类可读依据。"""
    for hit in result.get("hits") or []:
        chunk_id = hit.get("chunk_id")
        if chunk_id:
            refs[chunk_id] = {"title": hit.get("title"), "article_no": hit.get("article_no")}
    chunk_id = result.get("chunk_id")
    if chunk_id:
        refs[chunk_id] = {"title": result.get("title"), "article_no": result.get("article_no")}


def _looks_like_tool_markup(content: str) -> bool:
    return any(marker in (content or "") for marker in _TOOL_MARKUP_MARKERS)


def _message_of(response) -> tuple[str, list]:
    choices = getattr(response, "choices", None) or []
    if not choices:
        return "", []
    message = getattr(choices[0], "message", None)
    if message is None:
        return "", []
    content = getattr(message, "content", "") or ""
    tool_calls = list(getattr(message, "tool_calls", None) or [])
    return str(content).strip(), tool_calls


def _assistant_message(content: str, tool_calls: list) -> dict:
    return {
        "role": "assistant",
        "content": content or "",
        "tool_calls": [
            {
                "id": getattr(call, "id", "call_%d" % index),
                "type": "function",
                "function": {
                    "name": getattr(getattr(call, "function", None), "name", ""),
                    "arguments": getattr(getattr(call, "function", None), "arguments", "{}"),
                },
            }
            for index, call in enumerate(tool_calls)
        ],
    }


def _digest(result: dict) -> dict:
    """工具结果只留摘要进 trace/会话表，不复制正文。"""
    if "hits" in result:
        first = result["hits"][0]["chunk_id"] if result["hits"] else None
        return {"count": result.get("count", len(result["hits"])), "first_chunk_id": first}
    if "documents" in result:
        return {"count": result.get("count", len(result["documents"])), "truncated": result.get("truncated")}
    if "chunk_id" in result:
        return {"chunk_id": result["chunk_id"], "chars": len(result.get("text") or ""), "truncated": result.get("truncated")}
    return {"keys": sorted(result)}


def _format_anchor_block(payload: dict, *, is_xref: bool = False) -> str:
    """正文块：首行给定位信息（chunk_id / 标题 / 条号 / 效力标签 / 字符区间），第二行起是正文。"""
    head = "[%s] %s" % (payload.get("chunk_id"), payload.get("title") or "（无标题）")
    extra = []
    if payload.get("article_no"):
        extra.append(str(payload["article_no"]))
    if payload.get("heading_path"):
        extra.append(str(payload["heading_path"]))
    vlabel = (payload.get("validity_label") or "").strip()
    if vlabel and vlabel != "现行有效":
        extra.append("【%s】" % vlabel)
    if is_xref:
        extra.append("【1-hop关联条文】")
    if payload.get("char_start") is not None and payload.get("char_end") is not None:
        extra.append("字符 %s-%s" % (payload["char_start"], payload["char_end"]))
    if extra:
        head = "%s %s" % (head, " ".join(extra))
    return "%s\n%s" % (head, (payload.get("text") or "").strip())


def _collect_anchor_texts(
    conf,
    results,
    *,
    max_chars: int,
    dispatch,
    limit: int = AUTO_ANCHOR_LIMIT,
    refs: dict | None = None,
    allowed_ids: set[str] | None = None,
    flags_out: list[str] | None = None,
    evidence_out: dict[str, dict] | None = None,
):
    """对本次 `search_laws` 的命中自动取正文（并在生产路径补充最多 2 条 1-Hop 被引用条文）。"""
    ordered_ids: list[str] = []
    seen: set[str] = set()
    for result in results:
        if len(ordered_ids) >= limit:
            break
        for hit in result.get("hits") or []:
            if len(ordered_ids) >= limit:
                break
            chunk_id = hit.get("chunk_id")
            if not chunk_id or chunk_id in seen:
                continue
            seen.add(chunk_id)
            ordered_ids.append(chunk_id)

    entries: list[dict] = []
    blocks: list[str] = []
    if not ordered_ids:
        return entries, ""

    if dispatch is tools.dispatch:
        begin = time.perf_counter()
        safe_max = min(max(200, int(max_chars)), 2000)
        xref_ids = registry.expand_xref_for_conf(conf, ordered_ids, max_extra=2)
        all_ids = ordered_ids + [cid for cid in xref_ids if cid not in seen]
        batch_map = tools.get_anchors_batch(conf, all_ids, safe_max)
        per_ms = round(((time.perf_counter() - begin) * 1000) / max(1, len(all_ids)), 1)
        xref_set = set(xref_ids)
        for chunk_id in all_ids:
            is_xref = chunk_id in xref_set and chunk_id not in seen
            args = {"chunk_id": chunk_id, "max_chars": safe_max}
            entry = {
                "name": "get_anchor_text",
                "args": json.dumps(args, ensure_ascii=False),
                "ok": False,
                "elapsed_ms": per_ms,
            }
            if is_xref:
                entry["xref"] = True
            else:
                entry["auto"] = True
            payload = batch_map.get(chunk_id)
            if payload is not None:
                entry["ok"] = True
                entry["digest"] = _digest(payload)
                blocks.append(_format_anchor_block(payload, is_xref=is_xref))
                if refs is not None:
                    _collect_refs(payload, refs)
                if allowed_ids is not None:
                    allowed_ids.add(chunk_id)
                if evidence_out is not None:
                    evidence_out[chunk_id] = payload
                if flags_out is not None:
                    vstatus = payload.get("validity_status")
                    if vstatus == STATUS_AMENDED and FLAG_VERSION_AMENDED not in flags_out:
                        flags_out.append(FLAG_VERSION_AMENDED)
                    elif vstatus == STATUS_NOT_YET_EFFECTIVE and FLAG_VERSION_NOT_YET_EFFECTIVE not in flags_out:
                        flags_out.append(FLAG_VERSION_NOT_YET_EFFECTIVE)
            else:
                entry["code"] = "TOOL_RESULT_EMPTY"
            entries.append(entry)
        return entries, "\n\n".join(blocks)

    for chunk_id in ordered_ids:
        args = {"chunk_id": chunk_id, "max_chars": max_chars}
        entry = {
            "name": "get_anchor_text",
            "args": json.dumps(args, ensure_ascii=False),
            "ok": False,
            "auto": True,
        }
        begin = time.perf_counter()
        try:
            payload = dispatch(conf, "get_anchor_text", dict(args))
            entry["ok"] = True
            entry["digest"] = _digest(payload)
            blocks.append(_format_anchor_block(payload))
            if refs is not None:
                _collect_refs(payload, refs)
            if evidence_out is not None:
                evidence_out[chunk_id] = payload
        except tools.ToolError as exc:
            entry["code"] = exc.code
        except (TypeError, ValueError) as exc:
            entry["code"] = schema.ToolArgError.code
            entry["message"] = str(exc)[:120]
        entry["elapsed_ms"] = round((time.perf_counter() - begin) * 1000, 1)
        entries.append(entry)
    return entries, "\n\n".join(blocks)


def run(
    conf,
    query: str,
    *,
    client,
    settings: AgentSettings | None = None,
    quota: Quota | None = None,
    history: list[dict] | None = None,
    dispatch_fn=None,
    root: str = ".",
    on_token=None,
    on_refs=None,
) -> dict:
    """跑一次问答。`client` 必须注入（真客户端或假客户端），本函数不自己建连接。

    `on_token`／`on_refs` 只服务展示层：前者在末轮流式产出时逐块回调，后者在进入末轮前
    交出 `chunk_id -> {title, article_no}` 映射，便于页面把引用渲染成可读依据；不传时行为与
    非流式完全一致（测试与 CI 走这条路径）。
    """
    text = (query or "").strip()
    if not text:
        raise AgentError("INVALID_REQUEST", "query 不能为空")

    settings = settings or AgentSettings.from_conf(conf)
    quota = quota or Quota(settings)
    dispatch = dispatch_fn or tools.dispatch

    try:
        quota.start_question()
    except QuotaExceeded as exc:
        raise AgentError(exc.code, exc.message, exc.detail) from exc

    pre_jur = guardrail.check_pre_generation(text)
    if pre_jur.abstain:
        if on_token is not None:
            on_token(pre_jur.answer)
        return _result(
            pre_jur.answer,
            [],
            True,
            [],
            [pre_jur.flag] if pre_jur.flag else [],
            resolve_model(conf),
            [],
            0.0,
            quota,
            {},
        )

    model = resolve_model(conf)
    messages: list[dict] = [{"role": "system", "content": AGENT_SYSTEM_PROMPT}]
    for item in (history or [])[-settings.max_context_turns :]:
        messages.append({"role": item.get("role", "user"), "content": item.get("content", "")})
    messages.append({"role": "user", "content": text})

    flags: list[str] = []
    tool_trace: list[dict] = []
    search_payloads: list[dict] = []
    citation_refs: dict[str, dict] = {}
    evidence_chunks: dict[str, dict] = {}
    refs_sent = False
    allowed_ids: set[str] = set()
    answer = ""
    started = time.perf_counter()

    for turn in range(1, settings.max_turns + 1):
        try:
            quota.take_call()
        except QuotaExceeded as exc:
            raise AgentError(exc.code, exc.message, exc.detail) from exc

        tool_choice = "auto" if turn == 1 else None  # 末轮摘掉工具，见 `_call_model` 注释
        if tool_choice is None:
            if on_refs is not None and not refs_sent:
                on_refs(dict(citation_refs))
                refs_sent = True
            messages.append({"role": "system", "content": FINAL_ROUND_NUDGE})

        if on_token is not None and tool_choice is None:
            try:
                response = _call_model_stream(
                    client,
                    model,
                    list(messages),
                    settings.timeout_seconds,
                    on_token,
                    time.monotonic() + settings.timeout_seconds,
                )
            except _StreamTimeout as exc:
                flags.append(FLAG_AGENT_TIMEOUT)
                answer = exc.partial
                break
        else:
            try:
                response = LLM_EXECUTOR.run(
                    _call_model,
                    client,
                    model,
                    list(messages),
                    tool_choice,
                    settings.timeout_seconds,
                    timeout_s=float(settings.timeout_seconds),
                )
            except (TimeoutError, BulkheadBusyError):
                elapsed = round((time.perf_counter() - started) * 1000, 1)
                return _result(
                    "", [], True, [], [FLAG_AGENT_TIMEOUT], model, tool_trace, elapsed, quota, citation_refs
                )

        content, tool_calls = _message_of(response)

        if not tool_calls:
            if _looks_like_tool_markup(content):
                # 模型把工具调用写进了正文：既有害又不可用，标错并丢弃正文，避免把标记当答案入库
                flags.append(FLAG_TOOL_CALL_IN_CONTENT)
                answer = ""
                break
            if turn == 1:
                flags.append(FLAG_NO_TOOL)
            answer = content
            break

        if turn == settings.max_turns:
            flags.append(FLAG_TURN_LIMIT_HIT)
            answer = content
            break

        kept = tool_calls[: settings.max_tool_calls_per_turn]
        if len(tool_calls) > len(kept):
            flags.append(FLAG_TOOL_CALLS_TRUNCATED)
        messages.append(_assistant_message(content, kept))

        for call in kept:
            name = getattr(getattr(call, "function", None), "name", "")
            raw_args = getattr(getattr(call, "function", None), "arguments", "{}") or "{}"
            call_id = getattr(call, "id", "call_0")
            try:
                quota.take_tool()
            except QuotaExceeded:
                flags.append(FLAG_TOOL_CALLS_TRUNCATED)
                break

            entry = {"name": name, "args": raw_args, "ok": False}
            begin = time.perf_counter()
            try:
                payload = json.loads(raw_args) if isinstance(raw_args, str) else dict(raw_args)
                result = dispatch(conf, name, payload)
                entry["ok"] = True
                entry["digest"] = _digest(result)
                allowed_ids.update(_collect_ids(result))
                _collect_refs(result, citation_refs)
                if name == "get_anchor_text" and result.get("chunk_id"):
                    evidence_chunks[result["chunk_id"]] = result
                if name == "search_laws":
                    search_payloads.append(result)
                tool_content = json.dumps(result, ensure_ascii=False)
            except tools.ToolError as exc:
                entry["code"] = exc.code
                if exc.code == schema.ToolArgError.code:
                    flags.append(FLAG_TOOL_ARGS_INVALID)
                tool_content = json.dumps({"error": exc.code, "message": exc.message}, ensure_ascii=False)
            except (json.JSONDecodeError, TypeError, ValueError) as exc:
                entry["code"] = schema.ToolArgError.code
                flags.append(FLAG_TOOL_ARGS_INVALID)
                tool_content = json.dumps(
                    {"error": schema.ToolArgError.code, "message": "arguments 不是合法 JSON：%s" % exc},
                    ensure_ascii=False,
                )
            entry["elapsed_ms"] = round((time.perf_counter() - begin) * 1000, 1)
            tool_trace.append(entry)
            messages.append({"role": "tool", "tool_call_id": call_id, "content": tool_content})

        if turn < settings.max_turns and search_payloads:
            # 确定性取证：模型拿不到第二次工具窗口，正文由代码补齐后并入下一轮上下文
            auto_entries, body = _collect_anchor_texts(
                conf,
                search_payloads,
                max_chars=settings.max_tool_chars,
                dispatch=dispatch,
                refs=citation_refs,
                allowed_ids=allowed_ids,
                flags_out=flags,
                evidence_out=evidence_chunks,
            )
            tool_trace.extend(auto_entries)
            if body:
                messages.append(
                    {
                        "role": "system",
                        "content": "%s\n\n%s"
                        % (AUTO_ANCHOR_HEADER.format(max_chars=settings.max_tool_chars), body),
                    }
                )

    report = guardrail.verify_answer(answer, allowed_ids, evidence_chunks)
    for gflag in report.flags:
        if gflag not in flags:
            flags.append(gflag)
    elapsed = round((time.perf_counter() - started) * 1000, 1)
    return _result(
        answer,
        report.citations,
        report.citation_valid,
        report.invalid_citations,
        flags,
        model,
        tool_trace,
        elapsed,
        quota,
        citation_refs,
    )


def _collect_ids(result: dict) -> set[str]:
    """把工具结果里出现过的 chunk_id 收进白名单，供引用校验。"""
    ids: set[str] = set()
    for hit in result.get("hits") or []:
        if hit.get("chunk_id"):
            ids.add(hit["chunk_id"])
    if result.get("chunk_id"):
        ids.add(result["chunk_id"])
    return ids


def _result(
    answer: str,
    citations: list[str],
    valid: bool,
    invalid: list[str],
    flags: list[str],
    model: str,
    tool_trace: list[dict],
    elapsed_ms: float,
    quota: Quota,
    citation_refs: dict | None = None,
) -> dict:
    return {
        "answer": answer,
        "citations": citations,
        "citation_valid": valid,
        "invalid_citations": invalid,
        "flags": flags,
        "model": model,
        "tool_trace": tool_trace,
        "prompt_version": PROMPT_VERSION,
        "stateless_mode": True,
        "elapsed_ms": elapsed_ms,
        "quota": quota.snapshot(),
        "citation_refs": citation_refs or {},
    }
