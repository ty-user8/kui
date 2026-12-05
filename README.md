# 法律法规检索、评测与问答系统

面向中文法律法规 DOCX 语料的本地 RAG 检索与多轮问答项目。系统在单机 CPU 上完成文档解析、按条切分、双路索引（向量 + BM25）、RRF 融合检索、可复现离线评测，并提供 FastAPI 服务、检索回放页面与多轮问答 Agent 页面。

全库包含 150 篇国家法律法规数据库官方 DOCX（1,191,197 字、10,049 个切分片段），在 100 条人工核验的锚点评测集上，默认融合检索的 Recall@1 为 **0.7100**、Recall@5 为 **0.9000**、MRR 为 **0.7818**、nDCG@5 为 **0.8114**。离线检索与 CI 回归全程纯本地计算，不依赖外部向量库，也不发起 LLM API 调用。

## 目录

- [系统架构](#系统架构)
- [核心功能与实现](#核心功能与实现)
- [评测方法与基线指标](#评测方法与基线指标)
- [目录结构](#目录结构)
- [环境要求与快速开始](#环境要求与快速开始)
- [服务启动与常用命令](#服务启动与常用命令)
- [HTTP 接口](#http-接口)
- [多轮问答 Agent](#多轮问答-agent)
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
  query
    -> 查询归一化（NFKC + 空白折叠）
    -> 向量路 top-20 + BM25 top-20 -> RRF 融合 (k=60)
    -> 候选层元数据过滤（无命中自动放宽并标记 FILTER_RELAXED）
    -> 可选本地重排（bge-reranker-base，默认关闭，超时回退融合序）
    -> 输出：/search | /eval | /ingest | /trace | /ask（生成 + 规则引用校验）| 8501 检索回放页

多轮问答 Agent（Streamlit :8502，独立进程）
  user prompt
    -> 规则式上下文改写（指代/省略/相对年份，0 次模型调用，仅内部检索使用，界面保持原始提问）
    -> 第 1 轮 LLM（function calling：search_laws / filter_metadata / get_anchor_text / get_stats）
    -> 代码层串行执行工具 + 自动取证（按命中 chunk_id 取正文，最多 5 段）
    -> 第 2 轮 LLM（移除 tools 定义，流式生成中文答案）
    -> 规则引用校验（[chunk_id] 渲染为可读《法规名》与条号）
    -> SQLite 持久化（agent_sessions / agent_turns，与检索评测及 CI 完全隔离）
```

## 核心功能与实现

| 模块 | 实现方式 | 说明 |
| --- | --- | --- |
| 文档解析 | `python-docx` 按段落顺序拼接基准文本并记录 `[char_start, char_end)` | 校验扩展名、文件大小、OOXML 头与解压规模；保证 `基准字符 + 排除表格字符 = 总字符` |
| 标题与条号识别 | 段落样式（`Heading`）+ 正则双判章节标题，自动去重目录区；条号继承到同条全部款/项段落 | 150 篇语料中仅 5 篇使用 Word 标题样式；继承后按条切分条号覆盖率达 **98.48%**（9,896 / 10,049），其余 153 个为法规题注与 3 篇无条号决定 |
| 文本切分 | 默认 `article` 按「第X条」自然边界切分，单条超 512 字按 64 字重叠子切分；无条号文档回退固定窗口 | 避免条款被窗口截断或多条混装；另保留 `fixed`、`recursive`、`sliding` 与 `parent` 策略供对比切换 |
| 双路索引与融合 | `BAAI/bge-small-zh-v1.5` + FAISS `IndexIDMap2(IndexFlatIP)`；`jieba` + `BM25Okapi`；RRF (`k=60`) | 索引侧默认注入法规标题与缺失条号前缀，不修改 SQLite 正文及字符偏移；两路按排名融合，避免跨量纲归一化 |
| 过滤与降级 | 候选层 oversample×5 后按 `doc_id` / `category` / `authority` / `publish_date` 过滤 | 支持三条降级路径：`FALLBACK_BM25`（向量路异常）、`FALLBACK_RERANK_TIMEOUT`（重排超时）、`FILTER_RELAXED`（过滤为空放宽重试） |
| 增量入库与追踪 | 按 `text_sha256` 跳过未变更文档与批内重复内容，失败率超过 10% 整批回滚 | 单次检索明细以平台文件锁追加写入 `data/trace.jsonl`（正文截断 80 字摘要），支持幂等导入 SQLite `traces` 表 |
| 生成与引用校验 | 版本化 Prompt（`specs/08-prompts/`）+ 30 秒超时熔断 + 正则引用白名单校验 | 答案中 `[chunk_id]` 若越界不丢弃回答，返回 `citation_valid=false` 与 `CITATION_INVALID` 标记 |
| 多轮问答 Agent | 确定性两轮状态机 + 4 个只读工具 + 规则改写 + SQLite 会话存储 + 8502 流式前端 | 配额与 `/ask` 独立；页面仅展示原始提问、流式答案与可读法规依据，不暴露内部 ID、改写过程与工具轨迹 |

## 评测方法与基线指标

### 评测口径

- **稳定锚点**：评测集 `evals/cases.csv` 共 100 条人工确认用例（80 条 `dev` + 20 条 `holdout`，覆盖 36 篇法规），标注在文档基准文本的 `doc_id + 标题路径 + [char_start, char_end)` 区间上，不绑定具体 `chunk_id`，跨切分策略可直接对比。
- **映射规则**：按 `gold` 起点落入 chunk 区间判定命中；单 gold 下 `Recall@k` 与 `HitRate@k` 数值相同。
- **可复现与回归**：`run_id` 由随机种子、模型名及版本、切分策略与参数、标题增强开关、`top_k`、用例集哈希、语料清单哈希、文档数与归一化版本计算 SHA-256 前 12 位得到，不含日期。`scripts/ci_check.py` 按顺序校验：两次运行 `metrics.json` 逐字节一致 → `run_id` 与基线一致 → 计数型指标零退化、连续型指标允许 `1e-6` 容差。

### 当前基线（100 条全量）

基准配置存放在 `evals/baseline.json`（`run_id = r202ba41c7ead`，`article` 按条切分 + 标题/条号增强 + 向量/BM25 RRF 融合）：

| 方案（100 条全量，含 20 条 holdout） | Chunks | 条号覆盖率 | Recall@1 | Recall@3 | Recall@5 | MRR | nDCG@5 | HitRate@5 |
| --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| 历史基线：`fixed` (512/64) + 融合 | 2,704 | 53.85% | 0.5600 | 0.8600 | 0.9000 | 0.7045 | 0.7543 | 0.9000 |
| **当前基线：`article` + 标题/条号增强 + 融合** | **10,049** | **98.48%** | **0.7100** | **0.8600** | **0.9000** | **0.7818** | **0.8114** | **0.9000** |

### 主要消融对比（`dev` 80 条）

所有策略选型仅在 80 条 `dev` 上完成，`holdout` 20 条仅在最终基线验收时评估一次：

| 实验组（`dev` 80 条） | Chunks | Recall@1 | Recall@3 | Recall@5 | MRR | nDCG@5 | 结论 |
| --- | ---: | ---: | ---: | ---: | ---: | ---: | --- |
| `fixed` 纯向量 | 2,704 | 0.4750 | 0.7125 | 0.8375 | 0.6121 | 0.6683 | 稀疏精确匹配不足 |
| `fixed` 向量 + BM25 融合 | 2,704 | 0.5500 | 0.8500 | 0.8875 | 0.6948 | 0.7440 | 融合显著优于单路 |
| `recursive` 按章递归 + 融合 | 3,402 | — | — | 0.6875 | 0.5056 | — | 指标明显下降，不启用 |
| `sliding` 句子滑窗 + 融合 | 2,918 | — | — | 0.8375 | 0.6065 | — | 弱于固定窗口，不启用 |
| `parent` 父子切分 + 融合 | 3,090 / 1,084 | 0.5500 | 0.8125 | 0.8500 | 0.6865 | 0.7285 | 略低于单层，保留开关 |
| `fixed` + BM25(标题+条号) | 2,704 | 0.5625 | 0.8500 | 0.8875 | 0.7010 | 0.7486 | 轻微改善但仍多条混装 |
| `article` 按条切分（原文）+ 融合 | 10,049 | 0.6875 | 0.8375 | 0.9000 | 0.7706 | 0.8031 | R@1 提升 +13.75 pt |
| **`article` + 标题/条号增强 + 融合** | **10,049** | **0.7000** | **0.8625** | **0.9000** | **0.7769** | **0.8078** | **R@1 显著提升 +15.00 pt（bootstrap 95% CI `[+0.0250, +0.2625]`），选为默认** |

重排模型 `BAAI/bge-reranker-base` 在 CPU 上单条检索延迟 p50 为 5,288.8 ms、p95 为 7,385.7 ms（高于 3,000 ms 超时阈值），且配对 bootstrap 区间均跨越 0，因此默认关闭（可通过 `config.yaml` 或 CLI 参数按需开启）。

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
│   ├── ci_check.py             # 复现一致性与指标回归检查（本地与 CI 共用）
│   ├── smoke.py                # 端到端冒烟检查（入库幂等、索引一致、评测、路由装配）
│   └── normalize_lock.py       # 规范化本地 wheel 锁文件行并输出 deps_sha256
├── specs/                      # SQL 迁移（0001~0004）、OpenAPI 契约、Prompt 模板与设计文档
├── src/
│   ├── config.py               # YAML + 环境变量加载与参数校验
│   ├── trace.py                # 线程/进程安全的 JSONL trace 追加写入
│   ├── parse/                  # docx_reader.py（基准文本与守恒校验）、anchor.py（标题与条号）
│   ├── split/                  # article.py / fixed.py / recursive.py / sliding.py / parent.py
│   ├── index/                  # embedder.py / faiss_index.py / bm25_index.py
│   ├── retrieve/               # dense.py / hybrid.py / filtering.py / normalize.py / rerank.py
│   ├── eval/                   # mapping.py / metrics.py / bootstrap.py / runner.py
│   ├── store/                  # db.py（SQLite 连接、事务与迁移）、dao.py
│   ├── cli/                    # ingest.py / build_index.py / eval.py / import_traces.py
│   ├── api/                    # main.py / routes.py / service.py / errors.py
│   ├── generate/               # ask.py / citation.py
│   ├── ui/                     # view.py（8501 页面纯数据整理函数）
│   └── agent/                  # schema.py / tools.py / quota.py / memory.py / orchestrator.py / ui.py
├── tests/                      # 229 例单元测试（覆盖检索、切分、API、CI、生成与 Agent 全链路）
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
| 运行全部单元测试（229 例） | `.venv\Scripts\python.exe -m unittest discover -s tests -t .` |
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
  -d '{"query": "发明专利权的期限是几年", "top_k": 5, "filters": {"category": "法律"}}'
```

降级标记（`NO_MATCH`、`FALLBACK_BM25`、`FALLBACK_RERANK_TIMEOUT`、`FILTER_RELAXED`、`ASK_TIMEOUT`、`CITATION_INVALID`）随 HTTP 200 响应的 `reason` 与 `flags` 字段返回；非法请求、索引为空、缺密钥等异常按统一错误结构 `{"code", "message", "detail"}` 返回对应 4xx/5xx 状态码。

## 多轮问答 Agent

8502 独立页面（`app_agent.py` + `src/agent/`）提供基于语料库的多轮法规问答能力：

- **工具集合**：`search_laws`（复用检索链语义检索）、`filter_metadata`（基于 `manifest.json` 的白名单字段筛选）、`get_anchor_text`（按 `chunk_id` 取原文与偏移）、`get_stats`（统计语料库与索引规模）。所有工具入参均经 Pydantic 严格校验（`extra="forbid"`），模型可见 Schema 不使用条件组合关键字以保证兼容主流 OpenAI/DeepSeek function calling 接口。
- **两轮确定性编排**：第 1 轮调用模型选择工具（单轮上限 3 个）；代码层串行执行并对 `search_laws` 的命中结果自动调用 `get_anchor_text` 取回正文（去重后最多 5 段，单段按 `max_tool_chars` 截断）；第 2 轮移除 `tools` 参数并以流式方式生成最终中文回答，最后执行引用校验。
- **上下文记忆与展示**：多轮追问（如指代词、省略短句、相对年份）通过 `src/agent/memory.py` 的纯规则函数在检索前补全，0 次额外模型调用；页面聊天记录始终展示用户的原始提问，不暴露内部改写句、会话 ID、配额数字或工具链。
- **持久化与隔离**：会话与轮次存放在 SQLite 的 `agent_sessions` 与 `agent_turns` 表（按 `session_ttl_hours` 读时判定过期，无后台清理线程）；问答请求不写入 `data/runs/`、`data/trace.jsonl`、`runs` 表与 `traces` 表，配额计数器独立于 `/ask`。

## 配置说明

核心参数均在 `config.yaml` 中维护：

| 配置段 | 关键项 | 默认值 | 说明 |
| --- | --- | --- | --- |
| `split` | `strategy` / `chunk_size` / `overlap` / `inject_title` | `article` / `512` / `64` / `true` | 切分策略、超长条窗口参数与索引侧标题/条号增强开关 |
| `retrieval` | `top_k` / `candidate_k` / `rrf_k` / `use_bm25` / `use_rerank` | `5` / `20` / `60` / `true` / `false` | 返回条数、两路候选数、RRF 常数与开关 |
| `agent` | `max_turns` / `max_tool_calls_per_turn` / `max_context_turns` / `max_calls_per_session` / `timeout_seconds` / `session_ttl_hours` | `2` / `3` / `3` / `20` / `30` / `24` | 问答轮数、工具数、上下文轮数（前三项配置只可下调不可上调）与超时/会话 TTL |
| `llm` | `model_name` / `base_url` / `timeout_seconds` / `max_calls` | `deepseek-flash` / `https://api.deepseek.com` / `30` / `50` | `/ask` 与 Agent 共用的默认模型地址及 `/ask` 独立配额 |
| `server` | `api_host` / `api_port` / `ui_port` / `ui_port_agent` | `127.0.0.1` / `8000` / `8501` / `8502` | 服务监听地址与端口 |

## 数据来源、安全与已知限制

- **数据来源与合规**：语料来源于国家法律法规数据库官方公开 DOCX（依据《中华人民共和国著作权法》第五条），详见 `corpus/README.md`。同名不同公布日期的法规（水法、商标法、农业法各 2 版）按 `doc_id` 独立入库与检索。
- **安全与权限**：系统面向本地单机部署，无鉴权与默认账号；密钥仅从环境变量 `RAG_LLM_API_KEY` 读取，不落仓库与日志；不提供删库或删除数据命令，索引重建通过重新执行 CLI 覆盖生成；`trace.jsonl` 仅保留 ≤80 字正文摘要。
- **已知限制**：
  1. `bge-reranker-base` 在纯 CPU 上延迟较高（p50 约 5.3 s），默认关闭；有 GPU 或放宽超时时可在配置或 8501 页面中启用。
  2. 100 条评测集中仍有 10 条未进入 top-5（主要为跨文档主题相近或口语表达与法条措辞差异较大），后续可结合查询扩展或文档级初筛继续优化。
  3. 现有 100 条离线评测集覆盖单轮法规检索，多轮指代与对话问答尚未建立独立的多轮评测集。
  4. `/ask` 与 8502 问答页面依赖外部兼容 OpenAI 协议的模型接口，未设置 `RAG_LLM_API_KEY` 时仅影响生成接口，离线检索与评测不受影响。
