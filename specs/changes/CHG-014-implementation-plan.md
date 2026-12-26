# CHG-014 Serving Performance & ONNX INT8 Recall Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Eliminate per-request model/index reload & N+1 SQLite scans via an immutable process-level snapshot registry with bounded concurrency, replace post-filtering with native FAISS/BM25 pre-filtering, add a zero-lexicon corpus-derived exact statute+article router, and deliver ONNX Runtime INT8 CPU reranking as an on-demand high-precision tier.

**Architecture:** `src/retrieve/registry.py` manages an immutable `RuntimeSnapshot` keyed by `(db_path, index_dir, file mtimes, row counts, model config)` plus a semaphore-guarded `BoundedExecutor` for timeout-safe CPU inference. `IndexBundle` and `BM25Bundle` accept optional `allowed_positions` for zero-leakage pre-filtering; `ArticleRouter` derives statute aliases solely from `documents.title` and injects `(doc_id, canonical_article_no)` hits into weighted RRF (`exact_weight=2.5`); `Reranker` auto-selects quantized ONNX Runtime INT8 (`scripts/export_onnx.py`) with seamless PyTorch fallback.

**Tech Stack:** Python 3.13, FastAPI, SQLite, FAISS (`faiss-cpu` `IDSelectorBatch`), `rank_bm25`, `jieba`, `sentence-transformers`, `onnx`, `onnxruntime` (INT8 dynamic quantization), standard library `unittest`.

---

### Task 1: Dependencies, Lockfile & Configuration Schema

**Files:**
- Modify: `requirements.txt`
- Modify: `requirements.lock.txt`
- Modify: `specs/04-tech-choice.md`
- Modify: `config.yaml`
- Modify: `src/config.py`
- Modify: `src/cli/eval.py`
- Test: `tests/test_config_step1.py`

- [ ] **Step 1: Write failing config & `run_id` unit tests in `tests/test_config_step1.py`**
  - Verify `conf.model.rerank_backend == "auto"`, `conf.retrieval.rerank_top_n == 10`, `conf.retrieval.use_article_router is True`, invalid `rerank_backend` raises `ConfigError`, and `build_run_id` appends `;router=1` (and `;rerank=1/topn=10` when `use_rerank=True`) while staying backward-compatible when both are `False`.
- [ ] **Step 2: Run `unittest` on `tests/test_config_step1.py` and confirm RED**
- [ ] **Step 3: Implement `rerank_backend` and `use_article_router` in `src/config.py`, `config.yaml`, and `src/cli/eval.py`; refresh `requirements.txt`, `requirements.lock.txt` (`scripts/normalize_lock.py`), and `specs/04-tech-choice.md`**
- [ ] **Step 4: Run `unittest` on `tests/test_config_step1.py` and confirm GREEN**

---

### Task 2: Native Pre-filtering for FAISS, BM25 & `FilteredRetriever`

**Files:**
- Modify: `src/index/faiss_index.py`
- Modify: `src/index/bm25_index.py`
- Modify: `src/retrieve/dense.py`
- Modify: `src/retrieve/hybrid.py`
- Modify: `src/retrieve/filtering.py`
- Test: `tests/test_filtering.py`

- [ ] **Step 1: Write failing pre-filtering unit tests in `tests/test_filtering.py`**
  - Construct an index of 40 synthetic chunks where 38 distractors outscore 2 target chunks globally (`top_k * 5 = 25` would miss both under post-filtering). Assert `IndexBundle.search(..., allowed_positions=...)`, `BM25Bundle.search(..., allowed_positions=...)`, and `FilteredRetriever.search(...)` return the 2 target chunks with `flags == []` (no false `FILTER_RELAXED`), while an unmatched filter value still relaxes with `FILTER_RELAXED`.
- [ ] **Step 2: Run `unittest` on `tests/test_filtering.py` and confirm RED**
- [ ] **Step 3: Implement `allowed_positions` in `IndexBundle.search` (`faiss.IDSelectorBatch`), `BM25Bundle.search` (`get_batch_scores`), `DenseRetriever.search`, `HybridRetriever.search` (`allowed_chunk_ids`), and pre-filter pushdown in `FilteredRetriever`**
- [ ] **Step 4: Run `unittest` on `tests/test_filtering.py` and confirm GREEN**

---

### Task 3: Corpus-Derived Exact Statute + Article Router

**Files:**
- Create: `src/retrieve/article_router.py`
- Modify: `src/retrieve/hybrid.py`
- Test: `tests/test_article_router.py`

- [ ] **Step 1: Write failing router & weighted RRF tests in `tests/test_article_router.py`**
  - Test automatic alias derivation from `《中华人民共和国专利法》`, `《中华人民共和国审计法实施条例》`, and multi-version `《中华人民共和国商标法》` (2013 vs 2019 ordered by `publish_date` desc).
  - Test Arabic-to-Chinese article normalization (`第22条` -> `第二十二条`, `第1079条` -> `第一千零七十九条`, `第101条之1` -> `第一百零一条之一`).
  - Test `专利法第22条规定了什么` promotes the target chunk to Rank #1 via weighted RRF (`exact_weight=2.5`), respects `allowed_chunk_ids`, and emits `[]` when either statute alias or article number is absent.
- [ ] **Step 2: Run `unittest` on `tests/test_article_router.py` and confirm RED**
- [ ] **Step 3: Implement `src/retrieve/article_router.py` and integrate optional `router: ArticleRouter | None` + weighted `fuse` into `src/retrieve/hybrid.py`**
- [ ] **Step 4: Run `unittest` on `tests/test_article_router.py` and confirm GREEN**

---

### Task 4: Bounded Concurrency Bulkhead, ONNX INT8 Reranker & Export Script

**Files:**
- Create: `src/retrieve/executor.py`
- Create: `scripts/export_onnx.py`
- Modify: `src/retrieve/rerank.py`
- Test: `tests/test_rerank_onnx.py`

- [ ] **Step 1: Write failing bulkhead & ONNX/fallback tests in `tests/test_rerank_onnx.py`**
  - Test `BoundedExecutor`: when `max_workers=1` is occupied by a slow task, a concurrent submission immediately returns busy without spawning extra threads, and releases its slot once the background task completes even after caller timeout.
  - Test `Reranker`: prefers ONNX INT8 directory when present, formats titled input when `inject_title=True`, falls back cleanly to PyTorch or `FALLBACK_RERANK_UNAVAILABLE`, and exposes `FALLBACK_RERANK_BUSY` / `FALLBACK_RERANK_TIMEOUT`.
- [ ] **Step 2: Run `unittest` on `tests/test_rerank_onnx.py` and confirm RED**
- [ ] **Step 3: Implement `src/retrieve/executor.py`, dual-backend `src/retrieve/rerank.py`, and `scripts/export_onnx.py`**
- [ ] **Step 4: Run `unittest` on `tests/test_rerank_onnx.py` and export/verify `.cache/models/bge-reranker-base-onnx-int8` via `scripts/export_onnx.py`**

---

### Task 5: Warm `RuntimeSnapshot` Registry, Batch Anchor Fetch & API/UI Dual-Gear Wiring

**Files:**
- Create: `src/retrieve/registry.py`
- Modify: `src/eval/runner.py`
- Modify: `src/api/service.py`
- Modify: `src/api/routes.py`
- Modify: `src/api/main.py`
- Modify: `src/agent/tools.py`
- Modify: `src/agent/orchestrator.py`
- Modify: `app.py`
- Modify: `specs/07-api/openapi.yaml`
- Test: `tests/test_registry.py`

- [ ] **Step 1: Write failing registry, hot-reload, batch-anchor, and per-request `use_rerank` tests in `tests/test_registry.py`**
  - Assert repeated `service.search` calls reuse the exact same `RuntimeSnapshot` instance (0 extra `Embedder` loads), file mtime / DB chunk count change triggers atomic snapshot refresh, `service.get_anchors_batch` fetches 5 chunks in 1 SQLite query, `path_of` reports `"fused"` on rerank fallback, and `/search` accepts `use_rerank: bool | None`.
- [ ] **Step 2: Run `unittest` on `tests/test_registry.py` and confirm RED**
- [ ] **Step 3: Implement `src/retrieve/registry.py` and wire `runner.py`, `service.py`, `routes.py`, `main.py` (`lifespan` warmup), `tools.py`, `orchestrator.py`, `app.py`, and `openapi.yaml`**
- [ ] **Step 4: Run `unittest` on `tests/test_registry.py` and existing `tests/test_api.py` / `tests/test_agent_*.py` and confirm GREEN**

---

### Task 6: Empirical Benchmark, Baseline Refresh, Documentation & Remote PR

**Files:**
- Create: `scripts/bench_step1.py`
- Modify: `evals/baseline.json`
- Modify: `tests/test_ci_check.py`
- Modify: `README.md`

- [ ] **Step 1: Run `scripts/bench_step1.py` to measure cold vs warm `/search` latency, FP32 vs ONNX INT8 rerank latency & size, and 1000-round paired bootstrap 95% CIs**
- [ ] **Step 2: Run `python -m src.cli.eval` twice, update `evals/baseline.json` & `tests/test_ci_check.py`, and document verified metrics in `README.md`**
- [ ] **Step 3: Full verification gate (`compileall`, LF check, `fill_anchors.py --check`, full `unittest`, `smoke.py`, `ci_check.py`, keyword/secret scan)**
- [ ] **Step 4: Commit cleanly on `feat/perf-and-recall-step1`, push to `origin`, and open/deliver remote PR**
