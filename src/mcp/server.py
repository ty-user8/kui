"""零第三方 SDK 依赖的标准 MCP (Model Context Protocol) JSON-RPC 2.0 `stdio` 服务端。

启动方式（项目根目录下）：
    set RAG_DB_PATH=data\\rag.db
    set HF_HOME=.cache/models
    .venv\\Scripts\\python.exe -m src.mcp.server

关键设计：
1. `stdio` 帧纯净隔离：进程启动时第一时间保存底层协议输出句柄并将 `sys.stdout` 重定向到 `sys.stderr`，
   杜绝 `jieba`、`torch` 等第三方库初始化文本污染 JSON-RPC 输出流；
2. 零状态污染：内部检索一律 `write_trace=False`，不写 `data/runs/`、`data/trace.jsonl` 与评测表；
3. 同时暴露 5 个结构化工具（检索、元数据筛选、条文与 1-Hop 关联取证、库统计、四门禁防幻觉校验）
   以及 2 类 `legal://` 只读资源。
"""

from __future__ import annotations

import copy
import io
import json
import pathlib
import sys
from typing import Any, Callable

PROJECT_ROOT = pathlib.Path(__file__).resolve().parents[2]
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from pydantic import BaseModel, ConfigDict, Field, ValidationError  # noqa: E402

from src.agent import schema, tools  # noqa: E402
from src.config import ConfigError, load  # noqa: E402
from src.generate import guardrail  # noqa: E402
from src.infra.errors import ServiceError  # noqa: E402
from src.retrieve import registry  # noqa: E402
from src.services import rag_service as service  # noqa: E402

SERVER_NAME = "chinese-laws-rag-mcp"
SERVER_VERSION = "1.0.0"
SUPPORTED_PROTOCOLS = ("2025-03-26", "2024-11-05")
DEFAULT_PROTOCOL = "2024-11-05"

URI_STATS = "legal://corpus/stats"
URI_DOC_PREFIX = "legal://corpus/document/"


class VerifyLegalAnswerArgs(BaseModel):
    model_config = ConfigDict(extra="forbid")

    answer: str = Field(min_length=1, max_length=8000)
    chunk_ids: list[str] = Field(default_factory=list, max_length=20)


def _build_mcp_tool_list() -> list[dict]:
    items: list[dict] = []
    for raw in schema.TOOL_SCHEMAS:
        input_schema = copy.deepcopy(raw["parameters"])
        if raw["name"] == "search_laws":
            input_schema["properties"]["use_rerank"] = {
                "type": "boolean",
                "description": "可选：开启本地 ONNX INT8 重排高精度档",
            }
        elif raw["name"] == "get_anchor_text":
            input_schema["properties"]["expand_xref"] = {
                "type": "boolean",
                "description": "可选：同时返回最多 2 条 1-Hop 被引用关联条文（默认 true）",
            }
        items.append(
            {
                "name": raw["name"],
                "description": raw["description"],
                "inputSchema": input_schema,
            }
        )
    items.append(
        {
            "name": "verify_legal_answer",
            "description": "对法律回答执行四门禁核验（非空引用、白名单边界、法名条号回链、中阿数字归一的金额期限倍数原文对齐）。",
            "inputSchema": {
                "type": "object",
                "additionalProperties": False,
                "required": ["answer", "chunk_ids"],
                "properties": {
                    "answer": {"type": "string", "minLength": 1, "maxLength": 8000, "description": "待校验的含 [chunk_id] 引用回答文本"},
                    "chunk_ids": {
                        "type": "array",
                        "maxItems": 20,
                        "items": {"type": "string", "minLength": 1},
                        "description": "本轮允许作为依据的 chunk_id 列表",
                    },
                },
            },
        }
    )
    return items


MCP_TOOLS = _build_mcp_tool_list()


def _rpc_result(req_id: Any, result: dict) -> dict:
    return {"jsonrpc": "2.0", "id": req_id, "result": result}


def _rpc_error(req_id: Any, code: int, message: str, data: dict | None = None) -> dict:
    err: dict[str, Any] = {"code": code, "message": message}
    if data:
        err["data"] = data
    return {"jsonrpc": "2.0", "id": req_id, "error": err}


def _tool_response(payload: dict, *, is_error: bool = False) -> dict:
    return {
        "content": [{"type": "text", "text": json.dumps(payload, ensure_ascii=False)}],
        "structuredContent": payload,
        "isError": is_error,
    }


class McpServer:
    """无状态 MCP 请求分发器，可直接在单测中调用 `handle_message`，也可绑定 `stdio` 循环运行。"""

    def __init__(self, conf_loader: Callable[[], Any] = load) -> None:
        self._conf_loader = conf_loader

    def _conf(self):
        return self._conf_loader()

    def handle_message(self, message: dict) -> dict | None:
        if not isinstance(message, dict) or message.get("jsonrpc") != "2.0":
            return _rpc_error(message.get("id") if isinstance(message, dict) else None, -32600, "Invalid Request")

        method = message.get("method")
        has_id = "id" in message
        req_id = message.get("id")
        params = message.get("params") or {}

        # JSON-RPC 通知不带 id，按规范不得回包
        if not has_id:
            return None

        if method == "initialize":
            requested = str(params.get("protocolVersion") or DEFAULT_PROTOCOL)
            negotiated = requested if requested in SUPPORTED_PROTOCOLS else DEFAULT_PROTOCOL
            return _rpc_result(
                req_id,
                {
                    "protocolVersion": negotiated,
                    "capabilities": {
                        "tools": {"listChanged": False},
                        "resources": {"subscribe": False, "listChanged": False},
                    },
                    "serverInfo": {"name": SERVER_NAME, "version": SERVER_VERSION},
                },
            )

        if method == "ping":
            return _rpc_result(req_id, {})

        if method == "tools/list":
            return _rpc_result(req_id, {"tools": MCP_TOOLS})

        if method == "tools/call":
            return _rpc_result(req_id, self._call_tool(params))

        if method == "resources/list":
            return _rpc_result(
                req_id,
                {
                    "resources": [
                        {
                            "uri": URI_STATS,
                            "name": "法律法规语料库统计与版本效力概览",
                            "mimeType": "application/json",
                            "description": "包含全库文档与片段规模、类别/机关分布以及多版本修订/待施行法规清单。",
                        }
                    ]
                },
            )

        if method == "resources/templates/list":
            return _rpc_result(
                req_id,
                {
                    "resourceTemplates": [
                        {
                            "uriTemplate": URI_DOC_PREFIX + "{doc_id}",
                            "name": "单部法规元数据与条号目录",
                            "mimeType": "application/json",
                            "description": "按 doc_id 查询法规公布/施行日期、现行效力标签及全部入库条款锚点。",
                        }
                    ]
                },
            )

        if method == "resources/read":
            return self._read_resource(req_id, params)

        return _rpc_error(req_id, -32601, "Method not found: %s" % method)

    def _call_tool(self, params: dict) -> dict:
        if not isinstance(params, dict) or not params.get("name"):
            return _tool_response({"code": "INVALID_REQUEST", "message": "缺少工具名 name"}, is_error=True)

        name = str(params["name"])
        raw_args = dict(params.get("arguments") or {})

        try:
            conf = self._conf()
        except ConfigError as exc:
            return _tool_response({"code": "CONFIG_MISSING_KEY", "message": str(exc)}, is_error=True)

        try:
            if name == "search_laws":
                use_rerank = raw_args.pop("use_rerank", None)
                if use_rerank is not None and not isinstance(use_rerank, bool):
                    return _tool_response({"code": "TOOL_ARGS_INVALID", "message": "use_rerank 须为布尔值"}, is_error=True)
                args = schema.validate_args("search_laws", raw_args)
                flt_payload = tools._filter_payload(args)
                res = service.search(conf, args.query, args.top_k, flt_payload, write_trace=False, use_rerank=use_rerank)
                titles = tools._doc_titles(conf)
                vcat = registry.validity_catalog_for_conf(conf)
                hits = []
                for item in res["results"]:
                    vinfo = vcat.get(item.get("doc_id"))
                    hits.append(
                        {
                            "chunk_id": item["chunk_id"],
                            "doc_id": item["doc_id"],
                            "title": titles.get(item["doc_id"] or "", ""),
                            "article_no": item["article_no"],
                            "heading_path": item["heading_path"],
                            "score": item["score"],
                            "path": item["path"],
                            "validity_status": vinfo.status,
                            "validity_label": vinfo.label,
                        }
                    )
                return _tool_response({"hits": hits, "flags": list(res["flags"]), "count": len(hits)})

            if name == "get_anchor_text":
                expand_xref = raw_args.pop("expand_xref", True)
                if not isinstance(expand_xref, bool):
                    return _tool_response({"code": "TOOL_ARGS_INVALID", "message": "expand_xref 须为布尔值"}, is_error=True)
                args = schema.validate_args("get_anchor_text", raw_args)
                primary = tools.get_anchor_text(conf, args)
                xref_anchors: list[dict] = []
                if expand_xref:
                    extra_ids = registry.expand_xref_for_conf(conf, [args.chunk_id], max_extra=2)
                    if extra_ids:
                        batch = tools.get_anchors_batch(conf, extra_ids, args.max_chars)
                        xref_anchors = [batch[cid] for cid in extra_ids if cid in batch]
                out = dict(primary)
                out["xref_anchors"] = xref_anchors
                return _tool_response(out)

            if name in ("filter_metadata", "get_stats"):
                return _tool_response(tools.dispatch(conf, name, raw_args))

            if name == "verify_legal_answer":
                try:
                    v_args = VerifyLegalAnswerArgs.model_validate(raw_args)
                except ValidationError as exc:
                    return _tool_response({"code": "TOOL_ARGS_INVALID", "message": str(exc.errors()[0].get("msg", "参数错误"))}, is_error=True)
                max_c = int(getattr(conf.agent, "max_tool_chars", 2000))
                evidence = tools.get_anchors_batch(conf, v_args.chunk_ids, max_c) if v_args.chunk_ids else {}
                rep = guardrail.verify_answer(v_args.answer, set(v_args.chunk_ids), evidence)
                return _tool_response(
                    {
                        "passed": rep.passed,
                        "abstained": rep.abstained,
                        "citations": rep.citations,
                        "citation_valid": rep.citation_valid,
                        "invalid_citations": rep.invalid_citations,
                        "unverified_laws": rep.unverified_laws,
                        "unverified_articles": rep.unverified_articles,
                        "unverified_numbers": rep.unverified_numbers,
                        "flags": rep.flags,
                    }
                )

            return _tool_response({"code": "TOOL_NOT_FOUND", "message": "未知工具：%s" % name}, is_error=True)
        except (tools.ToolError, schema.ToolArgError, ServiceError) as exc:
            return _tool_response({"code": getattr(exc, "code", "TOOL_ERROR"), "message": str(exc)}, is_error=True)

    def _read_resource(self, req_id: Any, params: dict) -> dict:
        uri = str((params or {}).get("uri") or "")
        try:
            conf = self._conf()
        except ConfigError as exc:
            return _rpc_error(req_id, -32603, str(exc))

        if uri == URI_STATS:
            stats = tools.dispatch(conf, "get_stats", {})
            chunk_index = service.load_chunk_index(conf)
            vcat = registry.validity_catalog_for_conf(conf, chunk_index)
            non_default = [
                {
                    "doc_id": info.doc_id,
                    "status": info.status,
                    "label": info.label,
                    "publish_date": info.publish_date,
                    "effective_date": info.effective_date,
                }
                for info in sorted(vcat.by_doc_id.values(), key=lambda x: x.doc_id)
                if info.label != "现行有效"
            ]
            stats["multi_version_notices"] = non_default
            return _rpc_result(
                req_id,
                {"contents": [{"uri": uri, "mimeType": "application/json", "text": json.dumps(stats, ensure_ascii=False)}]},
            )

        if uri.startswith(URI_DOC_PREFIX):
            doc_id = uri[len(URI_DOC_PREFIX) :].strip()
            chunk_index = service.load_chunk_index(conf)
            doc_chunks = sorted(
                (meta for meta in chunk_index.values() if meta.get("doc_id") == doc_id),
                key=lambda m: int(m.get("seq") or 0),
            )
            if not doc_chunks:
                return _rpc_error(req_id, -32602, "未知文档 doc_id：%s" % doc_id)
            first = doc_chunks[0]
            vinfo = registry.validity_catalog_for_conf(conf, chunk_index).get(doc_id)
            payload = {
                "doc_id": doc_id,
                "title": first.get("title"),
                "category": first.get("category"),
                "authority": first.get("authority"),
                "publish_date": first.get("publish_date"),
                "effective_date": vinfo.effective_date or first.get("effective_date"),
                "validity_status": vinfo.status,
                "validity_label": vinfo.label,
                "chunk_count": len(doc_chunks),
                "articles": [
                    {
                        "chunk_id": m["chunk_id"],
                        "article_no": m.get("article_no"),
                        "heading_path": m.get("heading_path"),
                        "char_start": m.get("char_start"),
                        "char_end": m.get("char_end"),
                    }
                    for m in doc_chunks
                ],
            }
            return _rpc_result(
                req_id,
                {"contents": [{"uri": uri, "mimeType": "application/json", "text": json.dumps(payload, ensure_ascii=False)}]},
            )

        return _rpc_error(req_id, -32602, "未知资源 URI：%s" % uri)


def _read_frames(binary_in):
    """同时支持标准按行分隔 JSON-RPC 与 `Content-Length:` 头部帧。"""
    while True:
        line = binary_in.readline()
        if not line:
            break
        stripped = line.strip()
        if not stripped:
            continue
        if stripped.lower().startswith(b"content-length:"):
            length = int(stripped.split(b":", 1)[1].strip())
            # 跳过空行分隔符
            while True:
                hdr = binary_in.readline()
                if not hdr or not hdr.strip():
                    break
            body = binary_in.read(length)
            if not body:
                break
            yield body.decode("utf-8")
        else:
            yield stripped.decode("utf-8")


def main() -> int:
    # 将协议输出独立绑定到底层二进制缓冲，把全局 sys.stdout 重定向到 stderr，确保帧流零杂质
    proto_out = io.TextIOWrapper(sys.stdout.buffer, encoding="utf-8", newline="\n")
    sys.stdout = sys.stderr

    server = McpServer(conf_loader=load)
    for raw_frame in _read_frames(sys.stdin.buffer):
        try:
            msg = json.loads(raw_frame)
        except json.JSONDecodeError:
            err = _rpc_error(None, -32700, "Parse error")
            proto_out.write(json.dumps(err, ensure_ascii=False) + "\n")
            proto_out.flush()
            continue

        resp = server.handle_message(msg)
        if resp is not None:
            proto_out.write(json.dumps(resp, ensure_ascii=False) + "\n")
            proto_out.flush()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
