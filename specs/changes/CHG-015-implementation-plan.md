# CHG-015 Legal Cross-Reference, Temporal Validity, 4-Gate Guardrails & MCP Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Incrementally add 1-hop statutory cross-reference expansion, multi-version statute temporal validity governance, pre/post 4-gate anti-hallucination guardrails, a zero-dependency standard MCP `stdio` JSON-RPC 2.0 server, and a 60-case deterministic evaluation gate — verifying and pushing to remote after each milestone without altering existing retrieval baseline (`r4af3b6c0600f`) or adding third-party PyPI packages.

**Architecture:** `RuntimeSnapshot` derives an in-memory `CrossRefGraph` (`src/retrieve/xref.py`) and `ValidityCatalog` (`src/retrieve/validity.py`) at snapshot load time. `/ask` and Agent auto-evidence expand up to 2 1-hop referenced articles and attach validity labels/flags. `src/generate/guardrail.py` enforces pre-LLM confidence/jurisdiction abstention and post-LLM 4-gate verification (non-empty citation, whitelist membership, statute/article backlink, and bidirectional Chinese/Arabic numeric grounding). `src/mcp/server.py` exposes 5 tools and 2 `legal://` resources over `stdio` JSON-RPC 2.0 with strict `stdout` isolation. `scripts/eval_agent_guardrails.py` runs 60 deterministic cases at 0 LLM cost.

**Tech Stack:** Python 3.13 stdlib, SQLite, FAISS, `rank_bm25`, `pydantic`, `unittest`.

---

### Milestone M1: 1-Hop Cross-Reference Graph & Multi-Version Temporal Validity

**Files:**
- Create: `src/retrieve/xref.py`
- Create: `src/retrieve/validity.py`
- Modify: `src/retrieve/registry.py`
- Modify: `src/api/service.py`
- Modify: `src/agent/orchestrator.py`
- Modify: `src/generate/ask.py`
- Test: `tests/test_xref_validity.py`

- [ ] **Step 1: Write failing unit tests in `tests/test_xref_validity.py` and verify RED**
- [ ] **Step 2: Implement `CrossRefGraph` (`src/retrieve/xref.py`) and `ValidityCatalog` (`src/retrieve/validity.py`)**
- [ ] **Step 3: Wire into `RuntimeSnapshot`, `service.get_anchors_batch`, `service.answer`, `ask.build_context`, and `orchestrator._collect_anchor_texts`**
- [ ] **Step 4: Run full-pipeline verification (`compileall`, LF, `fill_anchors --check`, all `unittest`, `smoke.py`, `ci_check.py`), commit M1, and push `origin/feat/legal-guardrails-xref-mcp`**

---

### Milestone M2: Pre-LLM Abstention & Post-LLM 4-Gate Anti-Hallucination Verifier

**Files:**
- Create: `src/generate/guardrail.py`
- Modify: `config.yaml`
- Modify: `src/config.py`
- Modify: `src/generate/ask.py`
- Modify: `src/api/service.py`
- Modify: `src/agent/orchestrator.py`
- Test: `tests/test_guardrail.py`

- [ ] **Step 1: Write failing unit tests in `tests/test_guardrail.py` covering pre-LLM low-confidence/jurisdiction short-circuit (with Sino-foreign negative controls) and post-LLM 4 gates (`CITATION_MISSING`, `CITATION_INVALID`, `LAW_BACKLINK_MISMATCH`, `NUMERIC_UNVERIFIED` with Chinese/Arabic equivalence); verify RED**
- [ ] **Step 2: Implement `src/generate/guardrail.py` and wire config + `/ask` + `orchestrator.run`**
- [ ] **Step 3: Run full-pipeline verification, commit M2, and push `origin/feat/legal-guardrails-xref-mcp`**

---

### Milestone M3: Zero-Dependency Standard MCP `stdio` Server

**Files:**
- Create: `src/mcp/__init__.py`
- Create: `src/mcp/server.py`
- Test: `tests/test_mcp_server.py`

- [ ] **Step 1: Write failing unit & real-subprocess `stdio` E2E tests in `tests/test_mcp_server.py` (`initialize`, `ping`, `tools/list`, `tools/call` across all 5 tools including `verify_legal_answer`, `resources/list`, `resources/read`, and `stdout` frame purity); verify RED**
- [ ] **Step 2: Implement `src/mcp/server.py` with early `stdout -> stderr` redirection and JSON-RPC 2.0 handler**
- [ ] **Step 3: Run full-pipeline verification, commit M3, and push `origin/feat/legal-guardrails-xref-mcp`**

---

### Milestone M4: Multi-Turn Anti-Pollution Fix, 60-Case Deterministic Eval Gate & PR-A

**Files:**
- Modify: `src/agent/memory.py`
- Modify: `tests/test_agent_memory.py`
- Create: `evals/agent_guardrail_cases.json`
- Create: `scripts/eval_agent_guardrails.py`
- Create: `tests/test_eval_agent_guardrails.py`
- Modify: `README.md`
- Modify: `specs/changes/CHG-015-legal-guardrails-xref-mcp.md`

- [ ] **Step 1: Write failing anti-pollution memory tests & 60-case eval suite tests; verify RED**
- [ ] **Step 2: Implement cross-statute topic-switch protection in `src/agent/memory.py`, create `evals/agent_guardrail_cases.json` (60 cases across 4 categories) and `scripts/eval_agent_guardrails.py`, and update `README.md`**
- [ ] **Step 3: Run full-pipeline verification + `scripts/eval_agent_guardrails.py`, commit M4, push `origin/feat/legal-guardrails-xref-mcp`, and open PR-A on GitHub**
