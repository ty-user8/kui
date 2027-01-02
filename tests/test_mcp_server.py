"""M3 单测：零依赖标准 MCP JSON-RPC 2.0 服务端（协议协商、5 工具、2 资源与子进程 stdio 纯净度）。"""

from __future__ import annotations

import json
import os
import pathlib
import subprocess
import sys
import unittest

from src.config import load
from src.mcp.server import McpServer


def _has_local_db_and_index() -> bool:
    return pathlib.Path("data/rag.db").is_file() and pathlib.Path("data/index/faiss.idx").is_file()


class TestMcpProtocolInProcess(unittest.TestCase):
    def setUp(self):
        self._old_db = os.environ.get("RAG_DB_PATH")
        os.environ["RAG_DB_PATH"] = str(pathlib.Path("data") / "rag.db")
        os.environ.setdefault("HF_HOME", ".cache/models")
        self.server = McpServer(conf_loader=load)

    def tearDown(self):
        if self._old_db is None:
            os.environ.pop("RAG_DB_PATH", None)
        else:
            os.environ["RAG_DB_PATH"] = self._old_db

    def test_initialize_and_notifications_and_ping(self):
        init_resp = self.server.handle_message(
            {
                "jsonrpc": "2.0",
                "id": 1,
                "method": "initialize",
                "params": {"protocolVersion": "2024-11-05", "capabilities": {}, "clientInfo": {"name": "test"}},
            }
        )
        self.assertEqual(init_resp["id"], 1)
        self.assertEqual(init_resp["result"]["protocolVersion"], "2024-11-05")
        self.assertIn("tools", init_resp["result"]["capabilities"])
        self.assertIn("resources", init_resp["result"]["capabilities"])

        # Notification 不带 id，按 JSON-RPC 2.0 规范必须返回 None（不输出响应帧）
        notif = self.server.handle_message({"jsonrpc": "2.0", "method": "notifications/initialized"})
        self.assertIsNone(notif)

        ping = self.server.handle_message({"jsonrpc": "2.0", "id": 2, "method": "ping"})
        self.assertEqual(ping["result"], {})

    def test_tools_list_exposes_five_tools_with_input_schema(self):
        resp = self.server.handle_message({"jsonrpc": "2.0", "id": 3, "method": "tools/list"})
        tools = resp["result"]["tools"]
        names = [t["name"] for t in tools]
        self.assertEqual(
            names,
            ["search_laws", "filter_metadata", "get_anchor_text", "get_stats", "verify_legal_answer"],
        )
        for item in tools:
            self.assertIn("inputSchema", item)
            self.assertEqual(item["inputSchema"]["type"], "object")

    def test_unknown_method_returns_jsonrpc_32601(self):
        resp = self.server.handle_message({"jsonrpc": "2.0", "id": 9, "method": "nonexistent/method"})
        self.assertEqual(resp["error"]["code"], -32601)

    @unittest.skipUnless(_has_local_db_and_index(), "需要本地 data/rag.db 与 data/index")
    def test_tools_call_and_resources_read_and_trace_isolation(self):
        conf = load()
        trace_file = pathlib.Path(conf.paths.trace_file)
        before_size = trace_file.stat().st_size if trace_file.is_file() else None

        # 1) search_laws
        s_resp = self.server.handle_message(
            {
                "jsonrpc": "2.0",
                "id": 10,
                "method": "tools/call",
                "params": {"name": "search_laws", "arguments": {"query": "专利法第二十二条", "top_k": 2}},
            }
        )
        self.assertFalse(s_resp["result"]["isError"])
        s_data = json.loads(s_resp["result"]["content"][0]["text"])
        self.assertEqual(s_data["hits"][0]["article_no"], "第二十二条")
        top_cid = s_data["hits"][0]["chunk_id"]
        top_doc_id = s_data["hits"][0]["doc_id"]

        # 2) get_anchor_text（带版本效力与 1-hop 关联条文扩展）
        a_resp = self.server.handle_message(
            {
                "jsonrpc": "2.0",
                "id": 11,
                "method": "tools/call",
                "params": {"name": "get_anchor_text", "arguments": {"chunk_id": top_cid, "expand_xref": True}},
            }
        )
        self.assertFalse(a_resp["result"]["isError"])
        a_data = json.loads(a_resp["result"]["content"][0]["text"])
        self.assertIn("validity_status", a_data)
        self.assertIn("xref_anchors", a_data)

        # 3) verify_legal_answer（篡改数字应被四门禁检出）
        v_resp = self.server.handle_message(
            {
                "jsonrpc": "2.0",
                "id": 12,
                "method": "tools/call",
                "params": {
                    "name": "verify_legal_answer",
                    "arguments": {
                        "answer": f"授予发明专利需满足五十年期限要求。[{top_cid}]",
                        "chunk_ids": [top_cid],
                    },
                },
            }
        )
        self.assertFalse(v_resp["result"]["isError"])
        v_data = json.loads(v_resp["result"]["content"][0]["text"])
        self.assertFalse(v_data["passed"])
        self.assertIn("NUMERIC_UNVERIFIED", v_data["flags"])

        # 4) resources/read: stats + single document
        r_stats = self.server.handle_message(
            {"jsonrpc": "2.0", "id": 13, "method": "resources/read", "params": {"uri": "legal://corpus/stats"}}
        )
        stats_json = json.loads(r_stats["result"]["contents"][0]["text"])
        self.assertEqual(stats_json["documents"], 150)

        r_doc = self.server.handle_message(
            {
                "jsonrpc": "2.0",
                "id": 14,
                "method": "resources/read",
                "params": {"uri": f"legal://corpus/document/{top_doc_id}"},
            }
        )
        doc_json = json.loads(r_doc["result"]["contents"][0]["text"])
        self.assertEqual(doc_json["doc_id"], top_doc_id)
        self.assertTrue(doc_json["articles"])

        # 5) 确认 MCP 调用未污染 trace.jsonl
        after_size = trace_file.stat().st_size if trace_file.is_file() else None
        self.assertEqual(before_size, after_size)


@unittest.skipUnless(_has_local_db_and_index(), "需要本地 data/rag.db 与 data/index")
class TestMcpStdioSubprocessPurity(unittest.TestCase):
    def test_stdio_pipe_emits_only_valid_jsonrpc_frames_on_stdout(self):
        env = dict(os.environ)
        env["RAG_DB_PATH"] = str(pathlib.Path("data") / "rag.db")
        env.setdefault("HF_HOME", ".cache/models")

        requests = [
            {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {"protocolVersion": "2024-11-05"}},
            {"jsonrpc": "2.0", "method": "notifications/initialized"},
            {"jsonrpc": "2.0", "id": 2, "method": "tools/call", "params": {"name": "filter_metadata", "arguments": {"field": "category", "op": "eq", "value": ["行政法规"], "limit": 3}}},
        ]
        stdin_payload = "\n".join(json.dumps(r, ensure_ascii=False) for r in requests) + "\n"

        proc = subprocess.run(
            [sys.executable, "-m", "src.mcp.server"],
            input=stdin_payload.encode("utf-8"),
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            env=env,
            timeout=30,
            check=False,
        )
        self.assertEqual(proc.returncode, 0, proc.stderr.decode("utf-8", errors="replace"))
        lines = [ln for ln in proc.stdout.decode("utf-8").splitlines() if ln.strip()]
        # 2 条带 id 的请求应恰好对应 2 行合法 JSON-RPC 响应，不能混入任何日志杂质
        self.assertEqual(len(lines), 2, lines)
        frames = [json.loads(ln) for ln in lines]
        self.assertEqual([f["id"] for f in frames], [1, 2])
        self.assertFalse(frames[1]["result"]["isError"])


if __name__ == "__main__":
    unittest.main()
