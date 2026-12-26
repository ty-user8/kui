"""交叉编码器重排：支持 ONNX Runtime INT8 优先与 PyTorch 回退，超时/繁忙自动降级回融合序。

候选数 N 由覆盖率与延迟拐点实验确定，不硬编码。
rerank 分数与融合分数只做组内比较，不混排、不归一（两者量纲不可比）。
超时标记 `FALLBACK_RERANK_TIMEOUT`；并发槽位满载标记 `FALLBACK_RERANK_BUSY`；
模型缺失标记 `FALLBACK_RERANK_UNAVAILABLE`，均保持融合序返回。
"""

from __future__ import annotations

import pathlib
import time
from dataclasses import dataclass, field

import numpy as np

from src.retrieve.executor import RERANK_EXECUTOR, BoundedExecutor, BulkheadBusyError

TIMEOUT_FLAG = "FALLBACK_RERANK_TIMEOUT"
UNAVAILABLE_FLAG = "FALLBACK_RERANK_UNAVAILABLE"
BUSY_FLAG = "FALLBACK_RERANK_BUSY"
ONNX_INT8_FILENAME = "model.int8.onnx"
ONNX_MICRO_BATCH = 4


@dataclass
class RerankResult:
    hits: list[tuple[str, float]]
    flags: list[str] = field(default_factory=list)
    candidates: int = 0
    elapsed_ms: float = 0.0
    scored: bool = False


class _OnnxCrossEncoder:
    """基于 ONNX Runtime CPUExecutionProvider 的轻量交叉编码器推理封装。"""

    def __init__(self, model_dir: pathlib.Path, tokenizer=None, batch_size: int = ONNX_MICRO_BATCH) -> None:
        import onnxruntime as ort

        onnx_path = pathlib.Path(model_dir) / ONNX_INT8_FILENAME
        if not onnx_path.is_file():
            raise FileNotFoundError("找不到量化 ONNX 模型：%s" % onnx_path)
        if tokenizer is None:
            from transformers import AutoTokenizer

            tokenizer = AutoTokenizer.from_pretrained(str(model_dir), local_files_only=True)
        opts = ort.SessionOptions()
        opts.graph_optimization_level = ort.GraphOptimizationLevel.ORT_ENABLE_ALL
        self.session = ort.InferenceSession(str(onnx_path), sess_options=opts, providers=["CPUExecutionProvider"])
        self.tokenizer = tokenizer
        self.batch_size = max(1, int(batch_size))
        self._input_names = {inp.name for inp in self.session.get_inputs()}

    def predict(self, pairs: list[tuple[str, str]]) -> list[float]:
        """按长度排序分微批动态 padding 推理，避免单条长文把整批短条款撑满填充长度。"""
        if not pairs:
            return []
        order = sorted(range(len(pairs)), key=lambda idx: len(pairs[idx][0]) + len(pairs[idx][1]))
        scores = [0.0] * len(pairs)
        for offset in range(0, len(order), self.batch_size):
            batch_idx = order[offset : offset + self.batch_size]
            queries = [pairs[i][0] for i in batch_idx]
            texts = [pairs[i][1] for i in batch_idx]
            encoded = self.tokenizer(
                queries,
                texts,
                padding=True,
                truncation=True,
                max_length=512,
                return_tensors="np",
            )
            feed = {
                name: np.asarray(encoded[name], dtype="int64")
                for name in self._input_names
                if name in encoded
            }
            if "token_type_ids" in self._input_names and "token_type_ids" not in feed:
                feed["token_type_ids"] = np.zeros_like(feed["input_ids"], dtype="int64")
            logits = np.asarray(self.session.run(None, feed)[0], dtype="float32")
            flat = logits.reshape(len(batch_idx), -1)[:, 0]
            for pos, orig_idx in enumerate(batch_idx):
                scores[orig_idx] = float(flat[pos])
        return scores


class Reranker:
    """一次加载、按批打分；`predict` 与 `executor` 均可注入以便确定性测试。"""

    def __init__(
        self,
        conf,
        model_dir: pathlib.Path | None = None,
        predict=None,
        executor: BoundedExecutor | None = None,
        tokenizer=None,
    ) -> None:
        self.model_name = conf.model.rerank_name
        self.backend_pref = getattr(conf.model, "rerank_backend", "auto") or "auto"
        self.top_n = conf.retrieval.rerank_top_n
        self.timeout_ms = conf.retrieval.rerank_timeout_ms
        self._predict = predict
        self._executor = executor or RERANK_EXECUTOR
        self._model = None
        self.backend = "custom" if predict is not None else "none"
        if predict is None:
            self._model, self.backend = self._load(conf, model_dir, self.backend_pref, tokenizer=tokenizer)

    @staticmethod
    def _load(conf, model_dir: pathlib.Path | None, backend_pref: str, tokenizer=None) -> tuple[object | None, str]:
        cache_root = pathlib.Path(conf.model_cache_dir() or pathlib.Path(".cache/models"))
        short_name = conf.model.rerank_name.split("/")[-1]

        if backend_pref in ("auto", "onnx-int8"):
            onnx_dir = (
                pathlib.Path(model_dir)
                if (model_dir is not None and (pathlib.Path(model_dir) / ONNX_INT8_FILENAME).is_file())
                else cache_root / ("%s-onnx-int8" % short_name)
            )
            if (onnx_dir / ONNX_INT8_FILENAME).is_file():
                try:
                    return _OnnxCrossEncoder(onnx_dir, tokenizer=tokenizer), "onnx-int8"
                except Exception:
                    if backend_pref == "onnx-int8":
                        return None, "none"
            elif backend_pref == "onnx-int8":
                return None, "none"

        base = pathlib.Path(model_dir) if model_dir is not None else (cache_root / short_name)
        target = base if base.is_dir() else conf.model.rerank_name
        try:
            from sentence_transformers import CrossEncoder

            return CrossEncoder(str(target), device=conf.model.device), "torch"
        except Exception:
            return None, "none"

    @property
    def ready(self) -> bool:
        return self._predict is not None or self._model is not None

    def _score(self, query: str, pairs: list[tuple[str, str]]) -> list[float]:
        if self._predict is not None:
            return [float(item) for item in self._predict([(query, text) for _, text in pairs])]
        scores = self._model.predict([(query, text) for _, text in pairs])
        return [float(item) for item in scores]

    def rerank(
        self,
        query: str,
        candidates: list[tuple[str, float]],
        texts: dict[str, str],
        top_k: int | None = None,
        top_n: int | None = None,
        timeout_ms: int | None = None,
    ) -> RerankResult:
        """对候选重排；候选按融合序截到 `top_n`，输出前 `top_k`。"""
        limit_n = top_n or self.top_n
        limit_k = top_k or limit_n
        started = time.perf_counter()
        head = candidates[:limit_n]
        if not self.ready:
            return RerankResult(head[:limit_k], [UNAVAILABLE_FLAG], len(head), 0.0, False)
        if not head:
            return RerankResult([], [], 0, 0.0, False)

        pairs = [(chunk_id, texts.get(chunk_id, "")) for chunk_id, _ in head]
        timeout = (timeout_ms if timeout_ms is not None else self.timeout_ms) / 1000.0
        try:
            scores = self._executor.run(self._score, query, pairs, timeout_s=timeout)
        except BulkheadBusyError:
            return RerankResult(head[:limit_k], [BUSY_FLAG], len(head), (time.perf_counter() - started) * 1000, False)
        except Exception as exc:  # 超时或模型报错都降级，不抛给调用方
            flag = TIMEOUT_FLAG if exc.__class__.__name__ in ("TimeoutError", "CancelledError") else UNAVAILABLE_FLAG
            return RerankResult(head[:limit_k], [flag], len(head), (time.perf_counter() - started) * 1000, False)

        scored = [(chunk_id, float(score)) for (chunk_id, _), score in zip(pairs, scores)]
        scored.sort(key=lambda item: item[1], reverse=True)
        return RerankResult(
            scored[:limit_k],
            [],
            len(head),
            (time.perf_counter() - started) * 1000,
            True,
        )


class RerankedRetriever:
    """把重排接在融合检索之后：先取融合 top-N 候选，再按交叉编码器分数重排取 top-k。"""

    supports_prefilter = True

    def __init__(self, base, reranker: "Reranker", texts_of, top_n: int | None = None) -> None:
        self.base = base
        self.reranker = reranker
        self.texts_of = texts_of
        self.top_n = top_n or reranker.top_n
        self.last_flags: list[str] = []
        self.last_candidates = 0
        self.last_scored = False

    @property
    def ready(self) -> bool:
        return self.base.ready

    def search(
        self,
        query: str,
        top_k: int = 5,
        allowed_chunk_ids: set[str] | None = None,
    ) -> list[tuple[str, float]]:
        from src.retrieve.normalize import normalize_query

        normalized, _info = normalize_query(query)
        width = max(self.top_n, top_k)
        if allowed_chunk_ids is not None and getattr(self.base, "supports_prefilter", False):
            candidates = self.base.search(normalized, width, allowed_chunk_ids=allowed_chunk_ids)
        else:
            candidates = self.base.search(normalized, width)
        texts = self.texts_of([chunk_id for chunk_id, _ in candidates])
        result = self.reranker.rerank(normalized, candidates, texts, top_k=top_k, top_n=width)
        self.last_flags = list(getattr(self.base, "last_flags", [])) + list(result.flags)
        self.last_candidates = result.candidates
        self.last_scored = result.scored
        return result.hits
