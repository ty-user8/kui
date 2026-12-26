"""有界并发舱壁与 ONNX INT8 双后端重排器的单元测试。"""

from __future__ import annotations

import pathlib
import tempfile
import threading
import time
import unittest
from types import SimpleNamespace

import numpy as np
import onnx
from onnx import TensorProto, helper

from src.retrieve.executor import BoundedExecutor, BulkheadBusyError
from src.retrieve.rerank import (
    BUSY_FLAG,
    TIMEOUT_FLAG,
    UNAVAILABLE_FLAG,
    RerankedRetriever,
    Reranker,
)


def _make_tiny_onnx_reranker_dir(root: pathlib.Path) -> pathlib.Path:
    """构造一个真实可被 onnxruntime 加载执行的极简 ONNX 图（按序列非零 token 数打分），不依赖 1GB 权重即可单测 ORT 路径。"""
    out = root / "bge-reranker-base-onnx-int8"
    out.mkdir(parents=True, exist_ok=True)

    # 输入: input_ids [B, L] int64, attention_mask [B, L] int64 -> 输出: logits [B, 1] float32
    # 用 Cast(input_ids -> float) * Cast(attention_mask -> float) 对 axis=1 求和并扩维成 [B, 1]
    input_ids = helper.make_tensor_value_info("input_ids", TensorProto.INT64, [None, None])
    attn_mask = helper.make_tensor_value_info("attention_mask", TensorProto.INT64, [None, None])
    logits = helper.make_tensor_value_info("logits", TensorProto.FLOAT, [None, 1])

    axes_tensor = helper.make_tensor("axes", TensorProto.INT64, [1], [1])
    nodes = [
        helper.make_node("Cast", ["input_ids"], ["ids_f"], to=TensorProto.FLOAT),
        helper.make_node("Cast", ["attention_mask"], ["mask_f"], to=TensorProto.FLOAT),
        helper.make_node("Mul", ["ids_f", "mask_f"], ["prod"]),
        helper.make_node("ReduceSum", ["prod", "axes"], ["logits"], keepdims=1),
    ]
    graph = helper.make_graph(nodes, "tiny_reranker", [input_ids, attn_mask], [logits], initializer=[axes_tensor])
    model = helper.make_model(graph, opset_imports=[helper.make_opsetid("", 17)])
    model.ir_version = 8
    onnx.save(model, str(out / "model.int8.onnx"))
    return out


class _CharCodeTokenizer:
    """轻量确定性分词器替身，输出与 HuggingFace AutoTokenizer 一致的 numpy 批次结构。"""

    def __call__(self, queries, texts, padding=True, truncation=True, max_length=512, return_tensors="np"):
        rows = [[ord(ch) % 50 + 1 for ch in (q + "|" + t)[:max_length]] for q, t in zip(queries, texts)]
        width = max((len(r) for r in rows), default=1)
        ids = np.zeros((len(rows), width), dtype="int64")
        mask = np.zeros((len(rows), width), dtype="int64")
        for idx, row in enumerate(rows):
            ids[idx, : len(row)] = row
            mask[idx, : len(row)] = 1
        return {"input_ids": ids, "attention_mask": mask}


def _conf(cache_dir: pathlib.Path | None = None, backend: str = "auto", top_n: int = 10, timeout_ms: int = 3000):
    return SimpleNamespace(
        model=SimpleNamespace(
            rerank_name="BAAI/bge-reranker-base",
            rerank_backend=backend,
            device="cpu",
        ),
        retrieval=SimpleNamespace(rerank_top_n=top_n, rerank_timeout_ms=timeout_ms),
        model_cache_dir=lambda: cache_dir,
    )


class TestBoundedExecutor(unittest.TestCase):
    def test_rejects_immediately_when_slots_full_and_recovers_after_completion(self):
        executor = BoundedExecutor(max_workers=1, thread_name_prefix="test-bulkhead")
        gate = threading.Event()
        started = threading.Event()

        def blocking_job():
            started.set()
            gate.wait(timeout=2.0)
            return "done"

        holder = threading.Thread(target=lambda: executor.run(blocking_job, timeout_s=2.0))
        holder.start()
        self.assertTrue(started.wait(timeout=1.0))

        # 槽位被占满时新提交必须立刻抛 BulkheadBusyError，而不是无限排队
        with self.assertRaises(BulkheadBusyError):
            executor.run(lambda: "fast", timeout_s=1.0)

        gate.set()
        holder.join(timeout=2.0)
        # 后台任务真正完成后信号量归还，后续任务正常执行
        self.assertEqual(executor.run(lambda: 42, timeout_s=1.0), 42)


class TestOnnxReranker(unittest.TestCase):
    def test_loads_real_onnx_session_and_scores_deterministically(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = pathlib.Path(tmp)
            _make_tiny_onnx_reranker_dir(root)
            reranker = Reranker(_conf(cache_dir=root, backend="onnx-int8"), tokenizer=_CharCodeTokenizer())
            self.assertTrue(reranker.ready)
            self.assertEqual(reranker.backend, "onnx-int8")

            candidates = [("short", 0.9), ("much_longer_clause_text", 0.1)]
            texts = {"short": "短", "much_longer_clause_text": "这是一段明显更长因此累加分数更高的法条正文"}
            res = reranker.rerank("查询", candidates, texts, top_k=2)
            self.assertTrue(res.scored)
            self.assertEqual(res.flags, [])
            self.assertEqual(res.hits[0][0], "much_longer_clause_text")

    def test_explicit_onnx_backend_marks_unavailable_when_missing(self):
        with tempfile.TemporaryDirectory() as tmp:
            reranker = Reranker(_conf(cache_dir=pathlib.Path(tmp), backend="onnx-int8"))
            self.assertFalse(reranker.ready)
            res = reranker.rerank("q", [("a", 0.9), ("b", 0.8)], {"a": "1", "b": "2"}, top_k=2)
            self.assertIn(UNAVAILABLE_FLAG, res.flags)
            self.assertFalse(res.scored)

    def test_busy_bulkhead_degrades_to_fused_order_with_busy_flag(self):
        executor = BoundedExecutor(max_workers=1, thread_name_prefix="test-rerank-busy")
        gate = threading.Event()
        entered = threading.Event()

        def slow_predict(pairs):
            entered.set()
            gate.wait(timeout=2.0)
            return [1.0 for _ in pairs]

        reranker = Reranker(_conf(timeout_ms=2000), predict=slow_predict, executor=executor)
        t = threading.Thread(
            target=lambda: reranker.rerank("q1", [("a", 0.9), ("b", 0.8)], {"a": "A", "b": "B"}, top_k=2)
        )
        t.start()
        self.assertTrue(entered.wait(timeout=1.0))

        busy_res = reranker.rerank("q2", [("a", 0.9), ("b", 0.8)], {"a": "A", "b": "B"}, top_k=2)
        self.assertEqual([cid for cid, _ in busy_res.hits], ["a", "b"])
        self.assertIn(BUSY_FLAG, busy_res.flags)
        self.assertFalse(busy_res.scored)

        gate.set()
        t.join(timeout=2.0)

    def test_reranked_retriever_forwards_prefilter_and_tracks_scored_state(self):
        class FakeBase:
            ready = True
            supports_prefilter = True

            def __init__(self):
                self.seen_allowed = None

            def search(self, query, top_k=10, allowed_chunk_ids=None):
                self.seen_allowed = allowed_chunk_ids
                return [("a", 0.9), ("b", 0.8)]

        base = FakeBase()
        reranker = Reranker(_conf(timeout_ms=30), predict=lambda _p: (time.sleep(0.2) or [0.1, 0.9]))
        wrapped = RerankedRetriever(base, reranker, lambda ids: {i: i for i in ids}, top_n=2)
        hits = wrapped.search("q", top_k=2, allowed_chunk_ids={"a", "b"})
        self.assertEqual(base.seen_allowed, {"a", "b"})
        self.assertEqual([cid for cid, _ in hits], ["a", "b"])
        self.assertIn(TIMEOUT_FLAG, wrapped.last_flags)
        self.assertFalse(wrapped.last_scored)


if __name__ == "__main__":
    unittest.main()
