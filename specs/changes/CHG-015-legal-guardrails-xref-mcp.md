# 变更单 #015：法条交叉引用 1-Hop 展开、多版本效力治理、四门禁防幻觉护栏、MCP Server 与全链路确定性评测

- 日期 / 发起方：2027-01-02 / 用户
- 状态：**已确认并落地**
- 影响级别：垂直领域检索增强 + 生成防幻觉护栏 + MCP 协议接入层 + 确定性评测门禁（零新增第三方依赖、零表结构迁移）

## 1. 背景与目标

在完成 `CHG-014`（常驻检索快照、前置位图过滤、精确条号路由与 ONNX INT8 双档重排）后，检索底座已具备低延迟与高召回能力。围绕企业级 Legal RAG / Agentic RAG 的业务深度、安全风控、多客户端协议集成与评测闭环，本单在不引入外部重型中间件、不改动既有 SQLite 表结构与 100 条检索基线（`run_id = r4af3b6c0600f`）的前提下，分四个里程碑增量落地：

1. **M1 — 法条交叉引用 1-Hop 自动展开 + 多版本法规效力治理**：解决全库 491 个引致条文（如“依照本法第三十六条、第三十八条规定”）单条取证缺构成要件/罚则的问题，并对同名多版本法规（如 2019/2026 版《商标法》、2016 与待施行 2026 版《水法》）给出精确时效状态与修订提示。
2. **M2 — 前置置信度/管辖域拒答门控 + 后置四门禁事实核验**：在不增加本地重型模型权重的前提下，前置拦截低置信度无关问题与纯域外法律问题（省 LLM 调用），后置对实质性作答执行「非空引用、白名单边界、法名条号回链、中阿数字双向归一的数值期限原文对齐」四道确定性校验。
3. **M3 — 零依赖标准 MCP Server 协议封装**：基于 Python 标准库与既有 Pydantic 实现 MCP `stdio` JSON-RPC 2.0 服务端，严格隔离 `stdout`，对外暴露 5 个结构化工具与 `legal://` 资源供各类 AI 客户端即插即用。
4. **M4 — 多轮抗污染优化 + 60 条分层确定性评测门禁**：修复短问句显式切换新法规时的多轮主语污染，并建立 0 API 成本的 60 条 Agent 与护栏全链路回归评测集。

**推进约定**：按 **M1 → M2 → M3 → M4** 四个里程碑依次实现；每个里程碑完成后均执行全链路检测（`compileall` + LF 校验 + `fill_anchors.py --check` + 全量 `unittest` + `smoke.py` + `ci_check.py`）并推送远端分支 `origin/feat/legal-guardrails-xref-mcp`，全部通过后发起 PR；架构分层解耦在后续独立 PR（`CHG-016`）执行。

---

## 2. 四里程碑详细规格

### 2.1 里程碑 M1：法条交叉引用 1-Hop 展开与多版本法规效力治理

#### A. 内存交叉引用图 `src/retrieve/xref.py`
- **构建时机**：在 `RuntimeSnapshot` 构建时一次扫描 `chunks`（正文通过单次 `SELECT chunk_id, doc_id, text FROM chunks` 读取解析后释放原文，仅常驻轻量邻接字典 `edges: dict[str, tuple[str, ...]]`，内存占用 `< 200 KB`）。
- **识别模式**：
  1. **同法内引用**：匹配 `本(?:法|条例|规定|办法|决定|规则)(第[零〇一二三四五六七八九十百千两0-9]+条(?:之[零〇一二三四五六七八九十百千两0-9]+)?(?:[、和及与](?:第[零〇一二三四五六七八九十百千两0-9]+条(?:之[零〇一二三四五六七八九十百千两0-9]+)?))*)`，逐个归一为标准中文条号并映射到同 `doc_id` 下的目标 `chunk_id`（排除指向自身的自环）。
  2. **跨法显式引用**：匹配 `《([^》]{2,40})》\s*(第[零〇一二三四五六七八九十百千两0-9]+条(?:之[零〇一二三四五六七八九十百千两0-9]+)?)`，复用 `ArticleRouter` 映射至目标法规最新公布版的对应 `chunk_id`。
- **1-Hop 取证展开契约**：
  - `expand_1hop(seed_chunk_ids: list[str], max_extra: int = 2) -> list[str]`：按 `seed_chunk_ids` 排名顺序遍历邻接边，返回未出现在 `seed_chunk_ids` 中的前 `max_extra` 个关联 `chunk_id`。
  - 接入 `/ask`（`src/api/service.py:answer`）与 Agent 自动取证（`src/agent/orchestrator.py:_collect_anchor_texts`，仅在真实生产路径启用，每轮封顶补充 `max_extra = 2` 条并记 `xref=True`），补充条文同步加入引用校验白名单 `allowed_ids`。
  - `/search` 与 `/eval` 排序逻辑保持不变，确保 `evals/baseline.json`（`r4af3b6c0600f`）零变动。

#### B. 多版本法规时效状态机 `src/retrieve/validity.py`
- **数据源**：结合 `manifest.json`（含 `publish_date`、`effective_date`）与入库 `documents`，按规范化标题聚类同名法规。
- **状态枚举**（相对于基准日期 `as_of: str = YYYY-MM-DD`，默认取当天日期，支持测试显式注入）：
  - `effective`：已生效（`effective_date <= as_of` 或 `effective_date` 为空），且同标题下不存在已生效的更新版本；若同标题存在 `effective_date > as_of` 的待施行新版，附加 `pending_revision_date` 提示。
  - `not_yet_effective`：`effective_date > as_of`（已公布尚未施行）。
  - `amended`：同标题下存在另一篇已生效且 `publish_date` 更新的版本（附 `newer_doc_id` 与 `newer_publish_date`）。
- **接入方式**：
  - `service.get_anchors_batch` 返回每个片段的 `validity_status`、`validity_label`（如 `现行有效`、`已公布尚未施行（2027-03-22起施行）`、`已有新修订版（2026-06-26公布）`）与 `effective_date`。
  - `/ask` 与 Agent 拼装条文上下文头时自动附带 `validity_label`；当检索命中的条文包含 `amended` 或 `not_yet_effective` 状态时，在响应 `flags` 中追加 `VERSION_AMENDED` 或 `VERSION_NOT_YET_EFFECTIVE` 供调用方与页面感知。

---

### 2.2 里程碑 M2：四门禁法务防幻觉与置信度拒答护栏（`src/generate/guardrail.py`）

#### A. 前置拒答门控 `check_pre_generation`
- 入参：`query: str`、`dense_top1_score: float | None`、`has_exact_route: bool`、`min_dense_score: float = 0.55`。
- 判定规则：
  1. **域外本国法拦截（`ABSTAIN_OUT_OF_JURISDICTION`）**：查询命中明确域外法系词（如 `美国`、`欧盟`、`英国`、`日本`、`德国`、`法国`、`韩国`、`加拿大`、`澳大利亚` + 法律/专利/税/刑/诉讼等法务词，或 `GDPR`、`DMCA`），且**不含**涉华连接表达（`中国`、`我国`、`境内`、`国内`、`向外国`、`到中国`、`来华`、`外商`、`外资`、`跨境`、`引渡`、`出入境`、`海关`、`驻外`）时，直接短路拒答（0 次 LLM 调用）。
  2. **低语义置信度拦截（`ABSTAIN_LOW_CONFIDENCE`）**：当 `not has_exact_route` 且 `dense_top1_score is not None` 且 `dense_top1_score < min_dense_score`（默认 `0.55`，实测 `dev` 80 条库内最低分为 `0.5698`，库内零误杀）时，直接短路拒答（0 次 LLM 调用）。
- 配置开关：`config.yaml` 的 `retrieval` / `guardrail` 支持 `abstention_min_dense_score: 0.55`（设为 `0.0` 可关闭）。

#### B. 后置四门禁事实核验 `verify_answer`
- 入参：`answer: str`、`allowed_ids: set[str]`、`evidence_chunks: dict[str, dict]`（每项含 `title`、`article_no`、`text`）。
- 豁免条件：
  1. 若 `answer` 为空或明确属于合规拒答表达（包含 `不足以回答`、`未检索到`、`无法得出`、`不在当前语料`、`暂无相关条文` 等），返回 `abstained=True, valid=True, flags=[]`。
  2. 若本轮未执行任何条文检索（`not allowed_ids`，例如 Agent 仅调用了 `get_stats` 或 `filter_metadata`），跳过条文引用与数值回链门禁。
- 四道确定性门禁（对含 `allowed_ids` 的实质性条文回答依次执行，不丢弃原回答，违规项记入 `guardrail_flags`）：
  1. **Gate 1 非空引用（`CITATION_MISSING`）**：抽取不到任何 `[chunk_id]`（极短寒暄回复 `< 6` 字除外，兼容单测桩消息 `"好。"`）。
  2. **Gate 2 白名单边界（`CITATION_INVALID`）**：存在不在 `allowed_ids` 内的 `[chunk_id]`（保持与原 `citation.validate` 完全一致，`citation_valid=False`）。
  3. **Gate 3 法名与条号回链（`LAW_BACKLINK_MISMATCH`）**：答案正文中显式出现的 `《XX法/条例/规定》` 或 `第X条(之Y)`，经简称与中文数字归一后，必须在 `evidence_chunks`（优先所引 `citations`，无有效引用时查 `allowed_ids` 对应片段）的标题、条号或正文中出现。
  4. **Gate 4 关键数值与期限对齐（`NUMERIC_UNVERIFIED`）**：抽取答案正文（先剔除 `[chunk_id]` 与 `第X条/第X章/第X款/第X项` 结构编号）中的法定量词表达（数值 + 单位：`年`、`个月`、`月`、`日`、`天`、`小时`、`倍`、`元`、`万元`、`亿元`、`%`、`百分之...`），统一转换为标准阿拉伯数值 + 规范单位（如 `二十年 -> 20年`、`三十日/30天 -> 30日`、`百分之十 -> 10%`），核对其是否出现在证据原文同样提取的法定量词集合中。

---

### 2.3 里程碑 M3：零依赖标准 MCP Server（`src/mcp/server.py`）

- **启动方式**：`.venv\Scripts\python.exe -m src.mcp.server`（通过环境变量 `RAG_DB_PATH` 与 `HF_HOME` 指定本地库与模型目录）。
- **`stdio` 纯净度保障**：模块入口第一时间保留底层协议输出句柄 `_PROTO_OUT = sys.stdout`，随即将 `sys.stdout = sys.stderr`，确保 `jieba`、`torch`、`faiss` 导入期的任何输出全部流向 `stderr`。
- **JSON-RPC 2.0 协议支持**：
  - `initialize`：返回 `protocolVersion`（自适应客户端请求的 `2024-11-05` / `2025-03-26`）、`serverInfo`、`capabilities: {"tools": {}, "resources": {}}`。
  - `notifications/initialized`（无响应通知）、`ping`（返回 `{}`）。
  - `tools/list` & `tools/call`：
    1. `search_laws`（支持 `query`、`top_k`、`filters`、`use_rerank`）
    2. `filter_metadata`
    3. `get_anchor_text`（带版本效力标签与可选 `expand_xref: bool = True` 1-hop 关联条文返回）
    4. `get_stats`
    5. `verify_legal_answer`（入参 `answer`、`chunk_ids`，执行四门禁校验并返回结构化核验报告）
  - `resources/list`、`resources/templates/list`、`resources/read`：
    - `legal://corpus/stats`：语料规模、类别机关分布与多版本法规效力清单 JSON；
    - `legal://corpus/document/{doc_id}`：单部法规元数据、效力状态与条号列表 JSON。
- **隔离性**：内部工具调用一律设置 `write_trace=False`，不污染 `data/runs/`、`data/trace.jsonl`、`runs` 与 `traces` 表；Agent 既有 `schema.TOOL_SCHEMAS` 保持 4 个工具不变。

---

### 2.4 里程碑 M4：多轮抗污染修复与 60 条全链路确定性评测门禁

- **多轮改写抗污染（`src/agent/memory.py`）**：
  - `rewrite_query(query, turns, today=None, known_aliases=None)`：当触发 `ELLIPSIS`（短省略问句）或指代判断前，若当前 `query` 已经显式包含与上一轮不同的另一部法规名称（或满足 `..法/..条例/..规定` 明确新法规实体且不在上一轮问句中），判定为**跨法规话题切换**或**独立对比主语**——对于纯省略切换如 `那商标法呢？` 若需继承上一轮属性（如“发明专利权的期限是几年” -> “那商标法呢”），保留问题骨架但记明规则，若本句已是带独立谓语的新法提问（如 `商标法怎么规定的`）则不强拼不相关的旧句子；在评测集中对“同属性跨法追问”与“全新话题切换”双向验证。
- **60 条确定性评测集（`evals/agent_guardrail_cases.json` + `scripts/eval_agent_guardrails.py`）**：
  1. `memory_rewrite`（15 条）：代词继承、省略追问、相对年份、跨轮新话题不误拼；
  2. `xref_and_validity`（15 条）：真实库内引致条款 1-hop 准确展开、扇出封顶、2019/2026《商标法》与 2016/2026《水法》时效标签判定；
  3. `pre_abstention`（15 条）：无关闲聊与外国法精准短路拦截 + 涉外中国法零误杀；
  4. `post_four_gates`（15 条）：空引用、越界引用、法名条号篡改、期限/金额/倍数篡改与中阿数字等价表达核验。
  - 脚本计算各分项准确率、拦截率、误报率（FPR）与综合通过率，任一门禁低于阈值返回非零退出码；全程 0 次 LLM 调用。

---

## 3. 验收红线

1. 每个里程碑提交前均通过：`compileall`、0 个 `CRLF` 追踪文件、`fill_anchors.py --check`（100/100）、全量 `unittest`、`scripts/smoke.py`、`scripts/ci_check.py`（`run_id = r4af3b6c0600f` 两次逐字节一致）。
2. 不新增任何第三方 PyPI 依赖，`requirements.lock.txt` 保持不变。
3. 离线评测与 CI 保持 **0 次 LLM API 调用**。
