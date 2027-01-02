# 变更单 #016：四层单向依赖架构解耦与 AST 静态架构守护门禁

- 日期 / 发起方：2027-01-02 / 用户
- 状态：**已确认并执行**
- 影响级别：内部包分层解耦 + 静态架构契约测试（对外 HTTP / CLI / MCP / UI 接口与检索基线 100% 兼容）

## 1. 背景与依赖问题盘点

经全库 `src/**/*.py` AST 导入扫描，识别出 4 处跨层反向依赖与同层协议耦合：

1. **HTTP 服务层反向依赖 CLI 接入层**：`src.api.service` 直接导入 `src.cli.eval`（`build_run_id`、`METRIC_ORDER`、`sha256_file`）与 `src.cli.ingest`（`run_ingest`、`IngestAborted`）。
2. **Agent 工具层与 MCP 接入层反向依赖 HTTP 接入层**：`src.agent.tools` 与 `src.mcp.server` 直接依赖 `src.api.service` 与带 HTTP 状态码语义的 `src.api.errors.ApiError`。
3. **跨领域引用检索子包内的通用执行器**：`src.generate.ask` 与 `src.agent.orchestrator` 引用放在检索子包下的 `src.retrieve.executor`，且 `src.agent.orchestrator` / `src.agent.ui` 反向从 `src.generate.ask` 取模型配置解析函数。
4. **基础日志模块反向导入检索层**：`src.trace` 内部自检函数导入了 `src.retrieve.*` 与 `src.index.*`，打破基础设施层纯净性。

## 2. 目标四层单向依赖架构（Unidirectional Layered Architecture）

```text
L3 协议与展示适配层（互不依赖：api / cli / mcp / ui）
   ├── src.api.*          FastAPI HTTP (:8000)，将领域 ServiceError 映射为 HTTP ApiError
   ├── src.cli.*          命令行入口（ingest / build_index / eval / import_traces）
   ├── src.mcp.*          标准 MCP JSON-RPC 2.0 stdio 服务端
   └── src.ui.* / src.agent.ui   Streamlit 页面适配层 (:8501 / :8502)
          │  （仅允许向下依赖 L2 / L1 / L0，同层四个适配器之间零交叉引用）
          ▼
L2 应用服务与智能体编排层
   ├── src.services.*     协议无关的核心应用服务（rag_service.py）
   └── src.agent.{schema,quota,memory,tools,orchestrator}
          │  （仅允许向下依赖 L1 / L0）
          ▼
L1 核心领域能力层
   ├── 离线检索与入库评测子域（禁止导入 src.generate 与 openai）：
   │     src.parse.* / src.split.* / src.index.* / src.retrieve.* / src.ingest.* / src.eval.*
   └── 生成与护栏子域：
         src.generate.{llm,citation,guardrail,ask}
          │  （仅允许向下依赖 L0）
          ▼
L0 基础与基础设施层
   └── src.config / src.infra.{errors,executor,hashing} / src.store.{db,dao} / src.trace
```

## 3. 具体解耦动作与向后兼容保障

1. **新增 `src/infra/`（L0）**：
   - `src/infra/errors.py`：定义协议无关的结构化领域异常 `ServiceError(code, message, detail)`；`src/api/errors.py` 的 `ApiError` 继承 `ServiceError` 并附加 HTTP 状态码映射。
   - `src/infra/executor.py`：下沉 `BoundedExecutor`、`BulkheadBusyError`、`RERANK_EXECUTOR`、`LLM_EXECUTOR`；`src/retrieve/executor.py` 保留薄重导出垫片（`L1 -> L0` 合法）。
   - `src/infra/hashing.py`：下沉通用文件流 `sha256_file`。
   - `src/trace.py`：移除 `main()` 中对 `src.retrieve` / `src.index` 的跨层导入，改为纯 `TraceWriter` 读写与 4 线程并发文件锁自检。
2. **新增 `src/ingest/pipeline.py` 与 `src/eval/run_id.py`（L1），以及 `src/generate/llm.py`（L1）**：
   - 从 `src/cli/ingest.py` 下沉 `run_ingest`、`IngestAborted`、`build_document`、`decide_action` 等入库流水线至 `src/ingest/pipeline.py`；`src/cli/ingest.py` 仅保留命令行解析并重导出符号以兼容既有测试。
   - 从 `src/cli/eval.py` 下沉 `METRIC_ORDER`、`METRIC_NOTE`、`build_run_id`、`next_attempt`、`sha256_file` 至 `src/eval/run_id.py`；`src/cli/eval.py` 仅保留命令行与落盘入口并重导出符号。
   - 从 `src/generate/ask.py` 抽离 `resolve_model`、`resolve_base_url` 至 `src/generate/llm.py`，供 `ask` 与 `agent` 共同向下引用。
3. **新增 `src/services/rag_service.py`（L2）**：
   - 下沉协议无关的 `search`、`get_anchors_batch`、`load_chunk_index`、`load_chunk_texts`、`answer`、`eval_metrics`、`ingest`、`trace_items` 及校验/路径推导函数，统一抛出 `ServiceError`。
   - `src/agent/tools.py` 与 `src/mcp/server.py` 改为依赖 `src.services.rag_service` 与 `src.infra.errors.ServiceError`，彻底切断对 `src.api.*` 的依赖。
   - `src/api/service.py` 精简为 HTTP 服务门面（将 `ServiceError` 转换为 `ApiError`，保留全部原函数签名与可替换 `connect` 钩子）。
4. **新增 AST 静态架构契约单测 `tests/test_architecture_layers.py`**：
   - 全量解析 `src/**/*.py` 的 AST `Import` 与 `ImportFrom` 节点（含函数内延迟导入），强制校验：
     - 零未归类模块；
     - 零逆向跨层依赖（`rank(src) >= rank(dst)`）；
     - L3 四个适配器（`api`、`cli`、`mcp`、`ui`）之间零横向依赖；
     - 离线检索/入库/评测子域（`parse`/`split`/`index`/`retrieve`/`ingest`/`eval`）零导入 `src.generate` 或 `openai`。
