# 法律法规检索、评测与问答系统

面向中文法律法规 DOCX 语料的本地 RAG 检索与多轮问答项目。系统在单机 CPU 上完成文档解析、按条切分、双路索引（向量 + BM25）、RRF 融合检索、可复现离线评测，并提供 FastAPI 服务、检索回放页面与多轮问答 Agent 页面。

全库包含 150 篇国家法律法规数据库官方 DOCX（1,191,197 字、10,049 个切分片段）。在 100 条人工核验的锚点评测集上，系统提供双档位检索：默认低延迟档（混合检索 + 语料派生精确条号路由，常驻热态 `p50 = 41.7 ms`）Recall@1 为 **0.7200**、Recall@5 为 **0.9100**、MRR 为 **0.7918**；按需开启的 ONNX Runtime INT8 高精度重排档（`top_n=10`，单机 CPU `p50 = 267.4 ms`）Recall@1 达 **0.8100**、Recall@3 达 **0.9300**、Recall@5 达 **0.9400**、MRR 达 **0.8692**。离线检索与 CI 回归全程纯本地计算，不依赖外部向量库，也不发起 LLM API 调用。

## 目录

- [系统架构](#系统架构)
- [核心功能与实现](#核心功能与实现)
- [评测方法与基线指标](#评测方法与基线指标)
- [目录结构](#目录结构)
- [环境要求与快速开始](#环境要求与快速开始)
- [服务启动与常用命令](#服务启动与常用命令)
- [HTTP 接口](#http-接口)
- [多轮问答 Agent](#多轮问答-agent)
- [防幻觉护栏、交叉引用与 MCP 服务](#防幻觉护栏交叉引用与-mcp-服务)
- [配置说明](#配置说明)
- [数据来源、安全与已知限制](#数据来源安全与已知限制)

## 系统架构

```text
离线入库与索引
  corpus/docs/*.docx (150 篇)
    -> parse      python-docx 提取段落基准文本与字符区间，表格单独计数并排除
    -> anchor     样式 + 正则双判章节标题（跳过目录区），条号向下继承至款/项段落
    -> split      按条切分 article（超长条按 512/64 子切分；另支持 fixed/recursive/sliding/parent）
    -> SQLite     documents / chunks / parents / runs / eval_cases / traces / ingest_log
    -> FAISS      bge-small-zh-v1.5 (512d, L2 归一化) + 法规标题增强 -> IndexFlatIP (10,049 向量)
    -> BM25       jieba 分词 + 标题/条号增强 -> bm25.pkl (10,049 条)

在线检索与服务（FastAPI :8000 / Streamlit :8501）
  lifespan 预热常驻快照 RuntimeSnapshot（按库与索引文件指纹原子热切换）
  query
    -> 查询归一化（NFKC + 空白折叠）
    -> 原生前置位图过滤（FAISS IDSelectorBatch + BM25 子集打分；确无命中时放宽并标记 FILTER_RELAXED）
    -> 语料自动派生的精确法条号路由 + 向量路 top-20 + BM25 top-20 -> 加权 RRF 融合 (k=60)
    -> 可选高精度重排（ONNX Runtime INT8 量化 bge-reranker-base，有界并发舱壁隔离，超时/繁忙回退融合序）
    -> 输出：/search | /eval | /ingest | /trace | /ask（模型作答 + 规则引用校验）| 8501 检索回放页

多轮问答 Agent 与 MCP 协议适配（四层单向依赖：L0 基础设施 -> L1 领域引擎 -> L2 应用编排 -> L3 多协议适配）
  L3 接入层：FastAPI :8000 | Streamlit :8501/:8502 | CLI | MCP stdio Server（彼此零横向耦合，由 AST 架构测试强制守护）
  L2 编排层：rag_service 统一服务编排 + Agent 两轮确定性状态机
    -> 规则式上下文改写（指代/省略/相对年份/跨法规主语防污染，0 次模型调用，界面保持原始提问）
    -> 第 1 轮 LLM（function calling：search_laws / filter_metadata / get_anchor_text / get_stats）
    -> 代码层串行执行工具 + 自动取证（按命中 chunk_id 批量取正文与 1-Hop 关联引用）
    -> 第 2 轮 LLM（移除 tools 定义，流式生成中文答案）
    -> 前置拒答门控与后置四门禁核验（[chunk_id] 渲染为可读《法规名》与条号）
    -> SQLite 持久化（agent_sessions / agent_turns，与检索评测及 CI 完全隔离）
```

## 核心功能与实现

| 模块 | 实现方式 | 说明 |
| --- | --- | --- |
| 文档解析 | `python-docx` 按段落顺序拼接基准文本并记录 `[char_start, char_end)` | 校验扩展名、文件大小、OOXML 头与解压规模；保证 `基准字符 + 排除表格字符 = 总字符` |
| 标题与条号识别 | 段落样式（`Heading`）+ 正则双判章节标题，自动去重目录区；条号继承到同条全部款/项段落 | 150 篇语料中仅 5 篇使用 Word 标题样式；继承后按条切分条号覆盖率达 **98.48%**（9,896 / 10,049），其余 153 个为法规题注与 3 篇无条号决定 |
| 文本切分 | 默认 `article` 按「第X条」自然边界切分，单条超 512 字按 64 字重叠子切分；无条号文档回退固定窗口 | 避免条款被窗口截断或多条混装；另保留 `fixed`、`recursive`、`sliding` 与 `parent` 策略供对比切换 |
| 双路索引与精确路由 | `BAAI/bge-small-zh-v1.5` + FAISS `IndexIDMap2(IndexFlatIP)`；`jieba` + `BM25Okapi`；语料派生条号路由 + 加权 RRF (`k=60`) | 索引侧注入法规标题与条号前缀；仅从入库法规标题自动派生简称与中阿数字条号映射（零人工词表），结构化直达 `<法规名> + 第X条` 查询 |
| 常驻快照与前置过滤 | `RuntimeSnapshot` 内存指纹缓存 + `BoundedExecutor` 有界并发舱壁；FAISS `IDSelectorBatch` + BM25 子集打分 | 消除逐请求重载模型与全表扫描（热态检索 `p50 = 41.7 ms`，单法规过滤 `p50 = 19.5 ms`）；Agent 自动取证合并为单条批量 SQL 查询 |
| ONNX INT8 双档重排 | `scripts/export_onnx.py` 导出并动态 INT8 量化 `BAAI/bge-reranker-base`（`1,060.7 MB -> 265.9 MB`），自动回退 PyTorch | 按长度排序微批动态填充，CPU 单条重排延迟从历史 `5,288.8 ms` 降至 **`p50 = 267.4 ms`**；支持请求级 `use_rerank` 按需开启 |
| 增量入库与追踪 | 按 `text_sha256` 跳过未变更文档与批内重复内容，失败率超过 10% 整批回滚 | 单次检索明细以平台文件锁追加写入 `data/trace.jsonl`（正文截断 80 字摘要），支持幂等导入 SQLite `traces` 表 |
| 生成与防幻觉护栏 | 版本化 Prompt + 前置置信度/域外法拒答门控 + 后置四门禁核验（`src/generate/guardrail.py`） | 前置拦截低置信度无关问题与外国本国法（0 次模型调用）；后置校验非空引用、白名单、法名条号回链与中阿数字双向归一的金额/期限/倍数原文对齐 |
| 交叉引用与时效治理 | 内存 `CrossRefGraph` 1-Hop 关联展开 + `ValidityCatalog` 多版本法规时效状态机 | 自动识别全库 491 处条内/跨法引致条款并在问答取证时按预算补充（封顶 2 条）；区分现行有效、已公布尚未施行与已被新修订版替代 |
| 多轮问答与 MCP 服务 | 确定性两轮状态机 + 跨法规切换抗污染记忆 + 零依赖标准 MCP `stdio` Server（`src/mcp/server.py`） | 8502 流式前端仅展示原始提问与可读法规依据；同时通过 MCP JSON-RPC 2.0 暴露 5 个结构化工具与 `legal://` 资源供外部智能体客户端接入 |

## 评测方法与基线指标

### 评测口径

- **稳定锚点**：评测集 `evals/cases.csv` 共 100 条人工确认用例（80 条 `dev` + 20 条 `holdout`，覆盖 36 篇法规），标注在文档基准文本的 `doc_id + 标题路径 + [char_start, char_end)` 区间上，不绑定具体 `chunk_id`，跨切分策略可直接对比。
- **映射规则**：按 `gold` 起点落入 chunk 区间判定命中；单 gold 下 `Recall@k` 与 `HitRate@k` 数值相同。
- **可复现与回归**：`run_id` 由随机种子、模型名及版本、切分策略与参数、标题增强开关、`top_k`、用例集哈希、语料清单哈希、文档数与归一化版本计算 SHA-256 前 12 位得到，不含日期。`scripts/ci_check.py` 按顺序校验：两次运行 `metrics.json` 逐字节一致 → `run_id` 与基线一致 → 计数型指标零退化、连续型指标允许 `1e-6` 容差。

### 当前基线与双档位表现（100 条全量）

CI 回归基准存放在 `evals/baseline.json`（`run_id = r4af3b6c0600f`，默认低延迟档，无需在 CI 下载重排模型）；本地导出 ONNX INT8 权重后可按需开启高精度重排档：

| 方案（100 条全量，含 20 条 holdout） | Chunks | 单条延迟 p50 / p95 | Recall@1 | Recall@3 | Recall@5 | MRR | nDCG@5 | HitRate@5 |
| --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| 早期基线：`fixed` (512/64) + 融合（逐请求重载） | 2,704 | 326.0 / 513.5 ms | 0.5600 | 0.8600 | 0.9000 | 0.7045 | 0.7543 | 0.9000 |
| 按条切分：`article` + 标题/条号增强 + 融合 | 10,049 | — | 0.7100 | 0.8600 | 0.9000 | 0.7818 | 0.8114 | 0.9000 |
| **默认低延迟档（CI 基线）：+ 常驻快照 + 精确条号路由** | **10,049** | **41.7 / 58.5 ms** | **0.7200** | **0.8700** | **0.9100** | **0.7918** | **0.8214** | **0.9100** |
| **高精度重排档：+ ONNX INT8 重排（`top_n=10`）** | **10,049** | **267.4 / 454.2 ms** | **0.8100** | **0.9300** | **0.9400** | **0.8692** | **0.8874** | **0.9400** |

### 主要消融与性能对比（`dev` 80 条）

所有策略与候选数选型仅在 80 条 `dev` 上完成，`holdout` 20 条仅在最终验收时评估：

| 实验组（`dev` 80 条） | Chunks | Recall@1 | Recall@3 | Recall@5 | MRR | nDCG@5 | 结论 |
| --- | ---: | ---: | ---: | ---: | ---: | ---: | --- |
| `fixed` 纯向量 | 2,704 | 0.4750 | 0.7125 | 0.8375 | 0.6121 | 0.6683 | 稀疏精确匹配不足 |
| `fixed` 向量 + BM25 融合 | 2,704 | 0.5500 | 0.8500 | 0.8875 | 0.6948 | 0.7440 | 融合显著优于单路 |
| `article` + 标题/条号增强 + 融合 | 10,049 | 0.7000 | 0.8625 | 0.9000 | 0.7769 | 0.8078 | 按条切分 R@1 +15.00 pt |
| **默认低延迟档：+ 语料派生精确条号路由** | **10,049** | **0.7125** | **0.8750** | **0.9125** | **0.7894** | **0.8203** | **解决编号直达查询，`p50 = 41.7 ms`（单法前置过滤 `19.5 ms`）** |
| **高精度重排档：+ ONNX INT8 重排（`top_n=10`）** | **10,049** | **0.8000** | **0.9125** | **0.9250** | **0.8573** | **0.8747** | **相对无路由融合 R@1 +10.00 pt（95% CI `[+0.0125, +0.1875]`）、MRR +8.04 pt（95% CI `[+0.0292, +0.1342]`）显著提升** |

重排模型 `BAAI/bge-reranker-base` 经 `scripts/export_onnx.py` 导出并执行 INT8 动态量化后，磁盘权重由 `1,060.7 MB` 压缩至 `265.9 MB`（`3.99x`），单机 CPU 端到端重排检索延迟由同配置 PyTorch FP32 的 `p50 = 1,177.7 ms`（早期 512 窗口 `top_n=20` 为 `5,288.8 ms`）降至 **`p50 = 267.4 ms / p95 = 454.2 ms`**，稳定运行在 `3,000 ms` 超时预算内。

## 目录结构

```text
rag/
├── config.yaml                 # 运行配置（切分、检索、服务端口、Agent 配额、模型地址；不含密钥）
├── app.py                      # Streamlit 检索回放页（端口 8501）
├── app_agent.py                # Streamlit 多轮问答 Agent 页（端口 8502）
├── requirements.txt            # 顶层依赖清单（含 PyTorch CPU 安装说明）
├── requirements.lock.txt       # 锁定版本清单（73 行）
├── corpus/                     # 150 篇只读法规 DOCX、manifest.json 与采集脚本
├── evals/                      # 100 条评测用例、基线配置、锚点校验脚本与实验记录
├── scripts/
│   ├── download_model.py       # 从 HuggingFace API 分段下载权重并按 SHA-256 校验
│   ├── export_onnx.py          # 将本地重排模型导出为 ONNX 图并执行 INT8 动态量化
│   ├── bench_step1.py          # 冷热延迟、FP32/INT8 重排耗时与配对 Bootstrap 实测基准
│   ├── eval_agent_guardrails.py # 60 条多轮改写、交叉引用、时效与四门禁确定性评测（0 LLM 调用）
│   ├── ci_check.py             # 复现一致性与指标回归检查（本地与 CI 共用）
│   ├── smoke.py                # 端到端冒烟检查（入库幂等、索引一致、评测、路由装配）
│   └── normalize_lock.py       # 规范化本地 wheel 锁文件行并输出 deps_sha256
├── specs/                      # SQL 迁移（0001~0004）、OpenAPI 契约、Prompt 模板与设计文档
├── src/                        # 四层单向依赖架构（由 tests/test_architecture_layers.py AST 静态契约守护）
│   ├── config.py               # [L0] YAML + 环境变量加载与参数校验
│   ├── trace.py                # [L0] 线程/进程安全的 JSONL trace 追加写入
│   ├── infra/                  # [L0] errors.py（协议无关异常基类）、executor.py（有界并发舱壁）、hashing.py
│   ├── store/                  # [L0] db.py（SQLite 连接、事务与迁移）、dao.py
│   ├── parse/                  # [L1] docx_reader.py（基准文本与守恒校验）、anchor.py（标题与条号）
│   ├── split/                  # [L1] article.py / fixed.py / recursive.py / sliding.py / parent.py
│   ├── index/                  # [L1] embedder.py / faiss_index.py / bm25_index.py
│   ├── ingest/                 # [L1] pipeline.py（解析、切分、增量判定、事务入库与质量报告流水线）
│   ├── retrieve/               # [L1] registry.py / article_router.py / xref.py / validity.py / dense.py / hybrid.py / filtering.py / normalize.py / rerank.py
│   ├── eval/                   # [L1] run_id.py / mapping.py / metrics.py / bootstrap.py / runner.py
│   ├── generate/               # [L1] llm.py / ask.py / citation.py / guardrail.py
│   ├── services/               # [L2] rag_service.py（协议无关的检索、问答、评测与入库应用服务编排）
│   ├── agent/                  # [L2] schema.py / tools.py / quota.py / memory.py / orchestrator.py（ui.py 属 L3）
│   ├── cli/                    # [L3] ingest.py / build_index.py / eval.py / import_traces.py
│   ├── api/                    # [L3] main.py / routes.py / service.py / errors.py（FastAPI HTTP 适配层）
│   ├── mcp/                    # [L3] server.py（标准 MCP JSON-RPC 2.0 stdio 适配层）
│   └── ui/                     # [L3] view.py（8501 页面展示数据适配层）
├── tests/                      # 284 例单元测试（含 AST 分层架构契约、检索、切分、护栏、MCP、API、CI 与 Agent 全链路）
├── .github/workflows/eval.yml  # GitHub Actions 离线回归流水线
└── data/                       # 本地运行产物（rag.db、index/、runs/、trace.jsonl，不入库）
```

## 环境要求与快速开始

### 环境要求

- Python 3.13（项目使用 `.venv` 虚拟环境）
- 单机 CPU，可用内存 ≥ 4 GB，磁盘预留约 1.5 GB（含依赖、权重与本地索引）
- 离线检索与评测不需要 GPU，也不需要配置 LLM API Key

### 环境变量

| 变量名 | 必填 | 说明 |
| --- | --- | --- |
| `RAG_DB_PATH` | 是 | SQLite 数据库路径，例如 `data/rag.db`（未设置时报错，不使用隐式默认值） |
| `HF_HOME` | 推荐 | 本地模型权重目录，默认 `.cache/models` |
| `RAG_LLM_API_KEY` | 仅问答需要 | 调用 `/ask` 与 8502 Agent 页面的模型密钥，仅通过环境变量注入 |
| `RAG_LLM_MODEL` | 否 | 覆盖 `config.yaml` 中 `llm.model_name`（默认 `deepseek-flash`） |
| `RAG_LLM_BASE_URL` | 否 | 覆盖 `config.yaml` 中 `llm.base_url`（默认 `https://api.deepseek.com`） |

### 初始化与运行（Windows PowerShell）

```powershell
# 1. 创建虚拟环境并安装依赖（PyTorch 须指定 CPU 索引，勿直接 pip install -r requirements.txt）
python -m venv .venv
.venv\Scripts\python.exe -m pip install --index-url https://download.pytorch.org/whl/cpu torch==2.15.0+cpu
.venv\Scripts\python.exe -m pip install -r requirements.lock.txt

# 2. 设置环境变量
$env:RAG_DB_PATH = "data\rag.db"
$env:HF_HOME = ".cache/models"

# 3. 下载向量模型权重（约 92 MB，自动校验官方 SHA-256）
.venv\Scripts\python.exe scripts\download_model.py --repo BAAI/bge-small-zh-v1.5

# 4. 全量入库并构建向量索引与 BM25 索引
.venv\Scripts\python.exe -m src.cli.ingest --source full
.venv\Scripts\python.exe -m src.cli.build_index
.venv\Scripts\python.exe -m src.index.bm25_index

# 5. 运行全量评测（结果输出到终端与 data/runs/<run_id>/attempt-N/）
.venv\Scripts\python.exe -m src.cli.eval
```

> Linux / macOS 环境下将 `.venv\Scripts\python.exe` 替换为 `.venv/bin/python`，使用 `export` 设置环境变量即可；安装锁文件时可先过滤 `torch` 行（参考 `.github/workflows/eval.yml`）。

首次在 CPU 上全量入库约 4 秒，构建 10,049 条 512 维 FAISS 向量索引约 135 秒（约 20.1 MB），构建 BM25 索引约 4 秒（约 5.2 MB），之后单次 100 条评测耗时约 4 秒。

## 服务启动与常用命令

| 场景 | 命令 |
| --- | --- |
| 启动 FastAPI 接口（8000） | `.venv\Scripts\python.exe -m src.api.main` |
| 启动检索回放页（8501） | `.venv\Scripts\python.exe -m streamlit run app.py --server.port 8501` |
| 启动多轮问答 Agent 页（8502） | `.venv\Scripts\python.exe -m streamlit run app_agent.py --server.port 8502` |
| 启动标准 MCP 服务端（stdio） | `.venv\Scripts\python.exe -m src.mcp.server` |
| 运行全部单元测试 | `.venv\Scripts\python.exe -m unittest discover -s tests -t .` |
| 运行 60 条 Agent 与护栏评测 | `.venv\Scripts\python.exe scripts\eval_agent_guardrails.py` |
| 导出 ONNX INT8 量化重排模型 | `.venv\Scripts\python.exe scripts\export_onnx.py` |
| 运行高精度重排档全量评测 | `.venv\Scripts\python.exe -m src.cli.eval --rerank on` |
| 运行延迟与精度实测基准 | `.venv\Scripts\python.exe scripts\bench_step1.py` |
| 运行端到端冒烟检查 | `.venv\Scripts\python.exe scripts\smoke.py` |
| 运行离线回归判定（同 CI） | `.venv\Scripts\python.exe scripts\ci_check.py` |
| 校验评测集锚点与原文一致 | `.venv\Scripts\python.exe evals\tools\fill_anchors.py --check` |
| 将 `trace.jsonl` 导入 SQLite | `.venv\Scripts\python.exe -m src.cli.import_traces` |
| 切换切分策略实验入库 | `.venv\Scripts\python.exe -m src.cli.ingest --source full --strategy fixed --force` |

启动 8502 问答页面前需额外设置 `$env:RAG_LLM_API_KEY = "<your-api-key>"`。

## HTTP 接口

完整 OpenAPI 定义见 `specs/07-api/openapi.yaml`，默认监听 `http://127.0.0.1:8000`：

| 方法 | 路径 | 说明 |
| --- | --- | --- |
| `POST` | `/search` | 执行混合检索与元数据过滤，返回 top-k 锚点、分数、`path`（`dense`/`bm25`/`fused`/`rerank`）、`reason` 与 `flags` |
| `POST` | `/eval` | 按 `split`（`all`/`dev`/`holdout`）运行评测集，返回 `run_id` 与六项指标 |
| `POST` | `/ingest` | 触发增量入库（`v01_subset` 或 `full`，可选指定 `doc_ids`），重复调用幂等 |
| `GET` | `/trace` | 按 `run_id` / `case_id` / `limit` 直接读取 `data/trace.jsonl` 摘要 |
| `POST` | `/ask` | 检索 top-k 后拼装 Prompt 调用模型生成答案，并执行规则引用校验（需 `RAG_LLM_API_KEY`） |

请求示例：

```bash
curl -X POST http://127.0.0.1:8000/search \
  -H "Content-Type: application/json" \
  -d '{"query": "发明专利权的期限是几年", "top_k": 5, "filters": {"category": "法律"}, "use_rerank": true}'
```

降级标记（`NO_MATCH`、`FALLBACK_BM25`、`FALLBACK_RERANK_TIMEOUT`、`FILTER_RELAXED`、`ASK_TIMEOUT`、`CITATION_INVALID`）随 HTTP 200 响应的 `reason` 与 `flags` 字段返回；非法请求、索引为空、缺密钥等异常按统一错误结构 `{"code", "message", "detail"}` 返回对应 4xx/5xx 状态码。

## 多轮问答 Agent

8502 独立页面（`app_agent.py` + `src/agent/`）提供基于语料库的多轮法规问答能力：

- **工具集合**：`search_laws`（复用检索链语义检索）、`filter_metadata`（基于 `manifest.json` 的白名单字段筛选）、`get_anchor_text`（按 `chunk_id` 取原文与偏移）、`get_stats`（统计语料库与索引规模）。所有工具入参均经 Pydantic 严格校验（`extra="forbid"`），模型可见 Schema 不使用条件组合关键字以保证兼容主流 OpenAI/DeepSeek function calling 接口。
- **两轮确定性编排**：第 1 轮调用模型选择工具（单轮上限 3 个）；代码层串行执行并对 `search_laws` 的命中结果自动调用 `get_anchor_text` 取回正文（去重后最多 5 段，单段按 `max_tool_chars` 截断）；第 2 轮移除 `tools` 参数并以流式方式生成最终中文回答，最后执行引用校验。
- **上下文记忆与展示**：多轮追问（如指代词、省略短句、相对年份）通过 `src/agent/memory.py` 的纯规则函数在检索前补全，0 次额外模型调用；页面聊天记录始终展示用户的原始提问，不暴露内部改写句、会话 ID、配额数字或工具链。
- **持久化与隔离**：会话与轮次存放在 SQLite 的 `agent_sessions` 与 `agent_turns` 表（按 `session_ttl_hours` 读时判定过期，无后台清理线程）；问答请求不写入 `data/runs/`、`data/trace.jsonl`、`runs` 表与 `traces` 表，配额计数器独立于 `/ask`。

## 防幻觉护栏、交叉引用与 MCP 服务

### 1. 1-Hop 法条交叉引用展开与多版本时效治理
- **关联条文展开（`src/retrieve/xref.py`）**：常驻快照启动时自动解析全库 491 处条内自引用（如 `本法第三十六条、第三十八条`）与跨法显式引用（`《XX法》第Y条`）；在 `/ask` 与 Agent 取证阶段自动按排名补充最多 2 条未在 top-k 内的被引用条文并纳入引用白名单。
- **多版本时效状态机（`src/retrieve/validity.py`）**：针对同名多版本法规（《商标法》《水法》《农业法》），基于 `publish_date` 与 `effective_date` 自动标注 `现行有效`、`已公布尚未施行` 或 `已有新修订版`，并在响应 `flags` 中输出 `VERSION_AMENDED` / `VERSION_NOT_YET_EFFECTIVE`。

### 2. 前后置防幻觉护栏与 60 条确定性评测集
- **前置拒答门控（`src/generate/guardrail.py`）**：对向量 Top-1 余弦低于 `abstention_min_dense_score`（默认 `0.55`，无精确条号命中）的无关查询标 `ABSTAIN_LOW_CONFIDENCE`，对纯域外本国法查询（豁免涉外中国法）标 `ABSTAIN_OUT_OF_JURISDICTION`，直接短路省去大模型调用。
- **后置四门禁校验**：依次核验实质回答是否含非空引用（`CITATION_MISSING`）、引用 ID 是否在白名单内（`CITATION_INVALID`）、正文点名的法规/条号是否与证据回链一致（`LAW_BACKLINK_MISMATCH`），以及中阿数字双向归一后的年限/天数/倍数/金额/比例是否出现在原文中（`NUMERIC_UNVERIFIED`）。
- **确定性评测门禁**：`evals/agent_guardrail_cases.json` 共 60 条分层用例（多轮改写与跨法抗污染 15 条、1-Hop 引用与时效 15 条、前置拒答 15 条、后置四门禁 15 条），执行 `scripts/eval_agent_guardrails.py` 全量 **60 / 60（100%）** 通过，0 次 LLM 调用。

### 3. 标准 MCP Server 接入示例
`src/mcp/server.py` 基于标准库与 Pydantic 实现零额外依赖的 MCP JSON-RPC 2.0 `stdio` 服务端（强制将非协议输出重定向至 `stderr`），暴露 `search_laws`、`filter_metadata`、`get_anchor_text`、`get_stats`、`verify_legal_answer` 5 个工具以及 `legal://corpus/stats`、`legal://corpus/document/{doc_id}` 资源。客户端 `mcpServers` 配置示例：

```json
{
  "mcpServers": {
    "chinese-laws-rag": {
      "command": "D:/02-Projects/python/python project/rag/.venv/Scripts/python.exe",
      "args": ["-m", "src.mcp.server"],
      "cwd": "D:/02-Projects/python/python project/rag",
      "env": {
        "RAG_DB_PATH": "data/rag.db",
        "HF_HOME": ".cache/models"
      }
    }
  }
}
```

## 配置说明

核心参数均在 `config.yaml` 中维护：

| 配置段 | 关键项 | 默认值 | 说明 |
| --- | --- | --- | --- |
| `model` | `embedding_name` / `rerank_name` / `rerank_backend` | `BAAI/bge-small-zh-v1.5` / `BAAI/bge-reranker-base` / `auto` | 向量与重排模型名，`auto` 优先加载本地 ONNX INT8 量化模型并兼容 PyTorch 回退 |
| `split` | `strategy` / `chunk_size` / `overlap` / `inject_title` | `article` / `512` / `64` / `true` | 切分策略、超长条窗口参数与索引侧标题/条号增强开关 |
| `retrieval` | `top_k` / `candidate_k` / `rrf_k` / `rerank_top_n` / `use_bm25` / `use_article_router` / `use_rerank` | `5` / `20` / `60` / `10` / `true` / `true` / `false` | 返回条数、候选数、RRF 常数、重排候选数、精确条号路由与默认重排开关 |
| `agent` | `max_turns` / `max_tool_calls_per_turn` / `max_context_turns` / `max_calls_per_session` / `timeout_seconds` / `session_ttl_hours` | `2` / `3` / `3` / `20` / `30` / `24` | 问答轮数、工具数、上下文轮数（前三项配置只可下调不可上调）与超时/会话 TTL |
| `llm` | `model_name` / `base_url` / `timeout_seconds` / `max_calls` | `deepseek-flash` / `https://api.deepseek.com` / `30` / `50` | `/ask` 与 Agent 共用的默认模型地址及 `/ask` 独立配额 |
| `server` | `api_host` / `api_port` / `ui_port` / `ui_port_agent` | `127.0.0.1` / `8000` / `8501` / `8502` | 服务监听地址与端口 |

## 数据来源、安全与已知限制

- **数据来源与合规**：语料来源于国家法律法规数据库官方公开 DOCX（依据《中华人民共和国著作权法》第五条），详见 `corpus/README.md`。同名不同公布日期的法规（水法、商标法、农业法各 2 版）按 `doc_id` 独立入库与检索。
- **安全与权限**：系统面向本地单机部署，无鉴权与默认账号；密钥仅从环境变量 `RAG_LLM_API_KEY` 读取，不落仓库与日志；不提供删库或删除数据命令，索引重建通过重新执行 CLI 覆盖生成；`trace.jsonl` 仅保留 ≤80 字正文摘要。
- **已知限制**：
  1. 高精度重排档需要先通过 `scripts/download_model.py --repo BAAI/bge-reranker-base` 下载原始权重并执行 `scripts/export_onnx.py` 产出本地量化模型（约 266 MB）；未准备该权重时自动走 `FALLBACK_RERANK_UNAVAILABLE` 回退融合排序。
  2. 100 条评测集中开启重排后仍有 6 条未进入 top-5（主要为跨文档主题相近或口语表达与法条正式术语差异较大），后续可结合法条内交叉引用图谱展开继续优化。
  3. 多轮改写、交叉引用、时效与防幻觉护栏已建立 60 条离线确定性回归集（`evals/agent_guardrail_cases.json`），开放式自然对话生成的主观表达质量仍可结合业务反馈持续扩充。
  4. `/ask` 与 8502 问答页面依赖外部兼容 OpenAI 协议的模型接口，未设置 `RAG_LLM_API_KEY` 时仅影响生成接口，离线检索与评测不受影响。
