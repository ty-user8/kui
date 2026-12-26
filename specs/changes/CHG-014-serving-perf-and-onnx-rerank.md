# 变更单 #014：在线检索常驻预热、前置位图过滤、精确条号路由与 ONNX INT8 双档重排

- 日期 / 发起方：2026-12-26 / 用户
- 状态：**已确认并落地**
- 影响级别：服务架构 + 检索链路 + 第三方依赖（新增 `onnx`、`onnxruntime`）

## 1. 背景与目标

基于当前按条切分基线（`150` 篇文档、`10,049` 个片段，`run_id = r202ba41c7ead`），只读实测暴露出四个直接制约生产延迟与召回上限的问题：

1. **每次请求重复加载权重与全表扫描**：`src/api/service.py:search` 每次调用都重新构建 `Embedder`、读取 `faiss.idx`、反序列化 `bm25.pkl` 并重算 10,049 条文档的 `BM25Okapi` IDF，同时全表 `JOIN` SQLite；实测冷启动单次耗时 `25,442.4 ms`，同进程重复请求仍需 `313.9 ms`。Agent 自动取证对 top-5 逐条调用 `get_anchor_text`，单次问答触发 6 次全表扫描。
2. **临时线程池存在超时泄漏**：`src/retrieve/rerank.py` 与 `src/agent/orchestrator.py` 每次调用创建 `ThreadPoolExecutor(max_workers=1)`，超时后 `shutdown(wait=False)` 无法回收阻塞中的推理线程，并发场景下会堆积后台线程。
3. **后置过滤在窄条件下易失真**：`src/retrieve/filtering.py` 先取全局 `top_k × 5 = 25` 再按元数据过滤；当限定单部小体量法规或窄日期区间时，全局前 25 极易无命中并触发 `FILTER_RELAXED` 丢弃过滤条件，返回非目标法规。
4. **编号查询未直达且 CPU 重排过慢**：如 `C001`（`专利法第二十二条对授予发明专利的条件是怎么规定的`）在融合排序中仅排第 6；同时 `BAAI/bge-reranker-base` FP32 历史延迟高达 `p50 = 5,288.8 ms`，无法在 CPU 默认超时（`3,000 ms`）内稳定运行。

**本单目标**：

- 在线检索常驻预热与指纹热切换：热态混合检索单次延迟降至 `p50 < 50 ms`，Agent 自动取证合并为单次批量查询。
- 有界并发舱壁隔离：使用进程级共享有界线程池 + 非阻塞信号量替代逐请求建池，满载或超时快速降级回退。
- 原生前置位图过滤：FAISS `IDSelectorBatch` + BM25 子集打分，保证元数据过滤在任意子集规模下精确检索。
- 语料自动派生的精确法条号路由：零人工词表识别 `<法规名/简称> + 第X条` 并参与融合，消除编号类漏召回。
- ONNX Runtime INT8 量化重排与双档位设计：提供 `scripts/export_onnx.py` 离线导出 INT8 模型；默认档保持低延迟混合检索（不拖慢 CI、不强制下载 1.1 GB 重排权重），按需开启高精度重排档将 CPU 重排延迟压至数百毫秒级并将 `dev` `Recall@1` 提升至 `0.80` 左右。

**非目标（本单不做）**：

- 不引入外部缓存/向量数据库进程（Redis、Qdrant 等），保持单机 CPU 可独立运行。
- 不编写人工同义词表或针对评测集逐题调词，不触碰 `holdout` 集做任何参数选择。
- 不改变离线评测与 CI **0 次 LLM API 调用**的铁律。

---

## 2. 模块与接口设计

### 2.1 常驻检索快照与有界执行器（新增 `src/retrieve/registry.py`）

- **`SnapshotKey`（不可变元组）**：
  - 组成：`(resolved_db_path, resolved_index_dir, faiss_mtime_ns, bm25_mtime_ns, db_doc_count, db_chunk_count, embedding_name, embedding_revision, use_bm25, use_article_router, candidate_k, rrf_k)`。
  - 若 `index_dir` 下索引文件不存在，不缓存空快照，保持原有 `INDEX_EMPTY`（HTTP 409）路径。
- **`RuntimeSnapshot`**：
  - 持有：`key`、`run_id`、`embedder`、`faiss_bundle`、`bm25_bundle`、`chunk_index: dict[str, dict]`、`pos_by_chunk_id: dict[str, int]`、`bm25_pos_by_chunk_id: dict[str, int]`、`article_router: ArticleRouter | None`，以及按需延迟初始化的 `_reranker: Reranker | None`（仅当请求 `use_rerank=True` 时在锁内加载一次，默认低延迟档不占用重排模型内存）。
  - 热切换机制：`get_snapshot(conf) -> RuntimeSnapshot` 先计算轻量 `SnapshotKey`（仅 `stat()` 与 SQLite 计数），与当前缓存键一致时直接返回同一不可变实例；`/ingest` 落库或外部重建索引后键自动变化并原子替换引用，正在执行中的旧请求继续安全读完旧快照。
  - FastAPI 生命周期：`src/api/main.py` 在 `lifespan` 启动钩子中尝试预热 `get_snapshot(conf)`（若库/索引尚未初始化则跳过预热、不阻断服务启动）。
- **批量取证接口**：
  - `src/api/service.py` 新增 `get_anchors_batch(conf, chunk_ids: list[str], max_chars: int) -> dict[str, dict]`：元数据直接读快照 `chunk_index`，正文通过单条 `SELECT chunk_id, text FROM chunks WHERE chunk_id IN (...)` 一次取回；`src/agent/tools.py:get_anchor_text` 与 `src/agent/orchestrator.py:_collect_anchor_texts` 统一复用该批量路径。
- **有界并发舱壁 `BoundedExecutor`**：
  - 进程级固定容量 `ThreadPoolExecutor(max_workers=N)` + `threading.BoundedSemaphore(N)`（默认 `N = 2`）。
  - 提交任务前先 `semaphore.acquire(blocking=False)`：获取失败立即返回繁忙降级（重排标 `FALLBACK_RERANK_BUSY`），不排队积压；任务真正结束时由 `future.add_done_callback` 释放信号量，确保即使请求调用方提前超时返回，后台仍在跑的推理任务未结束前也不会放入超额新线程。

### 2.2 原生前置位图过滤（改造 `src/index/faiss_index.py`、`src/index/bm25_index.py`、`src/retrieve/filtering.py`）

- **`IndexBundle.search(query, top_k, allowed_positions: np.ndarray | None = None)`**：
  - `allowed_positions is None` 时走原 `self.index.search(vector, top_k)`。
  - 非空时构造 `sel = faiss.IDSelectorBatch(np.asarray(allowed_positions, dtype="int64"))` 与 `params = faiss.SearchParameters(sel=sel)`，执行 `self.index.search(vector, min(top_k, len(allowed_positions)), params=params)`；若为空数组直接返回 `[]`。
- **`BM25Bundle.search(query, top_k, allowed_positions: list[int] | None = None)`**：
  - `allowed_positions is None` 时保持原全量打分。
  - 非空时调用 `self.bm25.get_batch_scores(tokens, allowed_positions)` 仅对合法子集计算 BM25 分数并按降序取 `> 0` 的前 `top_k`。
- **过滤与降级语义（`FilteredRetriever`）**：
  1. 无过滤条件：直走底层检索器。
  2. 有过滤条件：先在内存 `chunk_index` 中筛出满足 `MetadataFilter.matches` 的 `allowed_chunk_ids`：
     - 若 `allowed_chunk_ids` 非空：将映射后的整数位置下传给底层检索器（向量路、BM25 路与精确条号路由均限制在该合法集合内），若子集内有命中则直接返回（无 `FILTER_RELAXED`）；
     - 若 `allowed_chunk_ids` 为空，或子集内两路检索均无任何命中：按既有契约去掉过滤条件重试一次无过滤检索，并标记 `FILTER_RELAXED`（若重试仍空则同时由上层判定 `NO_MATCH`）。

### 2.3 语料自动派生的精确法条号路由（新增 `src/retrieve/article_router.py`）

- **索引构建（纯内存、从 `documents` + `chunks` 自动派生，0 人工词表）**：
  - 对每篇文档 `title` 自动生成规范化别名集合：
    1. 去除书名号 `《》` 与首尾空白后的完整标题（如 `中华人民共和国专利法`）；
    2. 若以 `中华人民共和国` 开头且剥离后长度 `>= 3`，派生剥离前缀后的简称（如 `专利法`、`审计法实施条例`）；
    3. 若含中文括号修订尾注（如 `（2020年修正）`），同步派生去括号版本。
  - 建立两个内存映射：
    - `alias_to_docs: dict[str, list[str]]`（按别名长度降序做最长前缀/子串匹配；同名多版本法规按 `publish_date` 降序排列）；
    - `article_chunks: dict[tuple[str, str], list[str]]`（`(doc_id, canonical_article_no) -> [chunk_id, ...]`，按 `seq` 升序）。
- **查询解析与中文数字归一**：
  - 提取查询中的条号表达式 `第([零〇一二三四五六七八九十百千两\d]+)条(?:之([零〇一二三四五六七八九十百千\d]+))?`，将阿拉伯数字（如 `第22条`）确定性转换为与法条正文一致的中文数字（`第二十二条`）。
  - 在查询文本中按别名长度降序匹配法规别名（优先匹配紧邻条号左侧的别名，避免多法规对比句误绑）。
- **融合策略**：
  - 当同时识别出 `法规别名` 与 `条号` 且在 `article_chunks` 命中（如受 `allowed_chunk_ids` 约束则先求交集）时，将命中的 `chunk_id` 列表作为结构化精确路参与加权 RRF（路权重 `exact_weight = 2.5`，满足 `2.5 / (rrf_k + 1) > 2.0 / (rrf_k + 1)`，保证即使查询写阿拉伯数字 `专利法第22条` 未被稀疏分词命中，精确条款也稳定排在第 1 位，同时保留向量与 BM25 补充的关联条款）；
  - 当查询只含条号不含法规名、或只含法规名不含条号时，路由器返回空列表，完全交由向量 + BM25 处理，不做猜测式干预。

### 2.4 ONNX Runtime INT8 量化重排与双档位支持（新增 `scripts/export_onnx.py` + 改造 `src/retrieve/rerank.py`）

- **离线导出与量化脚本 `scripts/export_onnx.py`**：
  - 输入：本地 `$HF_HOME/bge-reranker-base`（默认 `.cache/models/bge-reranker-base`）。
  - 步骤：
    1. 使用 `torch.onnx.export` 导出 `AutoModelForSequenceClassification`（输入 `input_ids`、`attention_mask`，动态 batch 与 sequence 轴，opset 17）；
    2. 调用 `onnxruntime.quantization.quantize_dynamic` 对线性层权重量化为 `QuantType.QInt8`，输出 `model.int8.onnx`；
    3. 复制 tokenizer 配置文件并写入 `onnx-meta.json`（含源模型 `weights_sha256`、量化类型、导出参数），完成后删除中间未量化临时 ONNX 文件以节省磁盘。
  - 验证：脚本内置自检——对 3 组样本比对 PyTorch FP32 与 ONNX INT8 的 top-1 排序一致性并打印单次耗时。
- **`Reranker` 双后端与标题增强**：
  - `config.yaml` 新增：
    - `model.rerank_backend: auto`（枚举：`auto` / `onnx-int8` / `torch`）；
    - `retrieval.rerank_top_n: 10`（由 `dev` 覆盖率与延迟拐点确定）；
    - `retrieval.use_article_router: true`；
    - `retrieval.use_rerank: false`（默认保持低延迟档）。
  - `auto` 模式下优先查找 `$HF_HOME/<rerank_name>-onnx-int8/model.int8.onnx`：存在则用 `onnxruntime.InferenceSession`（`ORT_ENABLE_ALL`，`Providers=["CPUExecutionProvider"]`）配合 `AutoTokenizer` 按动态最短长度 padding 批量推理；不存在则无缝回退至原有 `CrossEncoder`（PyTorch）。
  - 重排文本口径：当 `split.inject_title=True` 时，传给重排器的段落文本统一格式为 `《{title}》\n{text}`（与向量索引一致，解决跨法规同结构条款在重排阶段丢失法名上下文的问题）。
  - 降级与 `path` 修正：重排走进程级 `BoundedExecutor`；若发生 `FALLBACK_RERANK_TIMEOUT`、`FALLBACK_RERANK_UNAVAILABLE` 或 `FALLBACK_RERANK_BUSY`，返回融合序并在 `flags` 中如实记录，同时 `service.path_of` 返回 `"fused"`（仅当实际完成重排打分时 `path` 才标为 `"rerank"`）。
- **按需开启高精度档入口**：
  - `POST /search` 与 `POST /ask` 请求体新增可选字段 `use_rerank: bool | None = None`（`None` 时跟随 `config.yaml`，传 `true`/`false` 时按请求覆盖；同步更新 `specs/07-api/openapi.yaml`）；
  - `python -m src.cli.eval` 新增 `--rerank` / `--no-rerank` 命令行开关；
  - 8501 回放页支持勾选对比默认融合档与 ONNX INT8 重排档。

---

## 3. 依赖变更登记（遵循 `specs/04-tech-choice.md`）

| 包 | 版本约束 | 用途 | 体积量级 | 备选与放弃理由 |
| --- | --- | --- | --- | --- |
| `onnx` | `>=1.16` | 将本地 PyTorch 重排模型导出为标准 ONNX 计算图 | ~15 MB | `torch.ao.quantization` 已在 PyTorch 2.15 标记废弃，延迟亦逊于 ORT |
| `onnxruntime` | `>=1.19` | CPU 图优化与 INT8 动态量化推理运行时 | ~18 MB | `optimum` 依赖树重且版本耦合强；直接用 `torch.onnx` + `onnxruntime` 轻量可控 |

安装后执行 `.venv\Scripts\python.exe -m pip freeze > requirements.lock.txt` 与 `.venv\Scripts\python.exe scripts/normalize_lock.py` 刷新规范化锁文件与 `deps_sha256`，并同步回写 `specs/04-tech-choice.md` 与 `requirements.txt`。

---

## 4. `run_id`、基线与 CI 兼容性

1. `src/cli/eval.py:build_run_id`：当 `conf.retrieval.use_article_router` 为 `True` 时在规范串末尾追加 `;router=1`；当评测显式开启 `use_rerank=True` 时追加 `;rerank=1/topn=%d`。
2. 默认配置（`use_article_router: true, use_rerank: false`）生成新的确定性 `run_id`，经 `dev` 验证无退化并在全量 100 条上实测两次逐字节一致后，更新 `evals/baseline.json` 与关联单测常量。
3. `.github/workflows/eval.yml`：锁文件哈希变化后自动重建一次缓存虚拟环境；CI 继续只下载 `BAAI/bge-small-zh-v1.5`（92 MB），不下载 1.1 GB 重排模型，保证流水线快速稳定且 **0 次 LLM 调用**。

---

## 5. 测试与验收标准

1. **单元测试（全部通过 `unittest` 运行）**：
   - `tests/test_registry.py`：验证同配置重复检索复用同一快照对象、索引文件 `mtime` 或库行数变化后自动热切换、`BoundedExecutor` 槽位占满立即返回 `FALLBACK_RERANK_BUSY` 且任务完成后正确归还信号量、批量取证 1 次查库取齐多条正文。
   - `tests/test_filtering.py`：验证窄元数据条件（全局 top-25 外但子集内存在目标）通过前置位图过滤 100% 命中且不误触发 `FILTER_RELAXED`；目标元数据确无匹配时仍正确降级 `FILTER_RELAXED`。
   - `tests/test_article_router.py`：验证完整法名/简称/`第22条`↔`第二十二条`/`第一百零一条之一`/同名多版本法规优先级，以及无条号或无特定法名查询时零误触发。
   - `tests/test_rerank_onnx.py`：验证 `Reranker` 的 ONNX INT8 后端与回退逻辑，以及重排降级时 `service.path_of` 如实回落为 `"fused"`。
2. **性能与精度实测基准（`scripts/bench_step1.py`）**：
   - 对比改造前后 `/search` 冷启动与热请求 `p50 / p95` 延迟；
   - 对比 PyTorch FP32 vs ONNX INT8 重排 `p50 / p95` 延迟、模型体积；
   - 输出 `dev` 80 条与全量 100 条在「默认低延迟档」与「ONNX INT8 高精重排档」下的六项指标及配对 Bootstrap 95% 置信区间（1000 轮，`seed=20261116`）。
3. **回归门禁**：
   - `evals/tools/fill_anchors.py --check` 100/100 通过；
   - 全量单元测试全绿；
   - `scripts/smoke.py` 与 `scripts/ci_check.py`（两次评测 `metrics.json` 逐字节一致）全部 PASS；
   - 工作区追踪文件 100% LF 行尾，无密钥与违规过程词。
