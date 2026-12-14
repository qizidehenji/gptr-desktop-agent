# 二次开发说明：持久化任务引擎 + 引用校验 Agent + Tauri 桌面客户端

本仓库在 gpt-researcher（commit `38bfe68`，Apache-2.0）基础上做了三层改造，全部带测试与可运行入口：

**与上游的差异（一眼可见）：**
- 后端/核心：改动 22 个文件（新增 2671 行 / 修改 47 行），新增 10 个模块：`backend/server/{db,task_store,task_manager,research_runner}.py`、`gpt_researcher/skills/fact_check.py`、`scripts/{mock_search,smoke_local}.py`、`tests/backend/test_task_engine.py`、`tests/test_fact_check.py`、本说明文档；上游原文件只改了 9 个（app.py、report_store.py、ws_security.py、agent.py、config 两处、skills/__init__.py、requirements、README）。
- 新增 8 个 HTTP/WS 接口：`POST/GET /api/tasks`、`GET /api/tasks/{id}`、`GET /api/tasks/{id}/events`、`POST /api/tasks/{id}/cancel`、`POST /api/tasks/{id}/retry`、`WS /ws/tasks/{id}`（seq 重放）；原 `/api/reports*` 全部兼容。
- 新增 21 个引用校验字段/配置（`FACT_CHECK*`）与 `research_tasks.fact_check` 列；新增 22 个测试用例（上游无这些测试）。
- 新增一个完整桌面客户端 `client/`（Vue 3 + TypeScript + Tauri 2 / Rust，80 个源码文件约 5k 行）：独立窗口 UI、本地 SQLite 历史、系统托盘、桌面通知、Markdown 导出。
- 上游原有的 `/ws`、`/api/reports`、`/report/`、`/api/chat` 行为保持不变（原有后端测试全部通过）。

| 模块 | 对应改动 | 主要文件 |
|---|---|---|
| ① 存储层 + 持久化异步任务引擎 + 成本/可观测 | `backend/server/db.py`、`report_store.py`、`task_store.py`、`task_manager.py`、`research_runner.py`、`app.py` | JSON 文件 → SQLAlchemy 异步 ORM（默认 SQLite/aiosqlite）；任务队列、状态机、取消/重试、断线按 seq 回放、重启恢复、预算熔断、超时、分阶段成本 |
| ② 引用校验 Agent（Fact-check） | `gpt_researcher/skills/fact_check.py`、`agent.py`、`config/variables/*` | 生成后逐条引用核验（LLM-as-judge），输出每条 claim 的 verdict / confidence / reason / evidence 与汇总指标 |
| ③ Tauri 2 桌面客户端 | `client/`（Vue 3 + TypeScript + Vite + Tauri 2 / Rust） | 任务创建与时间线（WS 断线续传）、引用校验面板、本地 SQLite 历史（离线可看）、托盘/通知、导出 .md |

---

## 一、存储层 + 持久化任务引擎（R1 + R2 + R7）

### 1.1 设计

- **默认 SQLite，`DATABASE_URL` 可切 MySQL/PostgreSQL 异步驱动**（如 `mysql+asyncmy://user:pw@host/db`），schema 不变。
- 表：
  - `reports`：替代旧 `data/reports.json`（字段：question / answer / brief / ordered_data / chat_messages / timestamp / created_at / updated_at）。旧 JSON 在首次启动时自动导入一次（幂等）。
  - `research_tasks`：任务状态（queued / running / succeeded / failed / cancelled）、stage、progress、error、result_report_id、sources、attempts/max_attempts、timeout_s、budget_usd、cost_usd、step_costs、fact_check(JSON)、各时间戳。
  - `task_events`：追加式事件日志，`UNIQUE(task_id, seq)`；承载进度回放与可观测信息。
- SQLite 连接参数：WAL、busy_timeout=5000、foreign_keys=ON。
- 简单的**增量迁移**：`Database.create_all()` 之后检查模型新增列并用 `ALTER TABLE ... ADD COLUMN` 补齐（只针对 SQLite），旧库升级无需删库。
- `ReportStore` 对外方法签名不变（`list_reports` / `get_report` / `upsert_report` / `delete_report`），原有 `/api/reports` 路由与测试全部兼容。

### 1.2 任务引擎（`TaskManager`）

- 状态机：`queued → running → succeeded | failed | cancelled`。
- `TASK_WORKERS`（默认 2）个 worker 消费内存 `asyncio.Queue`；任务行落库，worker 抢占用条件更新（只允许从 queued 迁到 running）。
- **取消**：queued 直接置 cancelled；running 取消对应 asyncio 任务，runner 在 `CancelledError` 时持久化 cancelled 状态。**完成后迟到的成功/失败不会覆盖已取消状态**（`_mark_*` 先检查状态）。
- **重试**：仅 failed/cancelled 可重试，受 `max_attempts` 限制，超限返回 409；重试复用同一 task 行，事件流连续。
- **重启恢复**：`start()` 时把 DB 里仍为 queued 的任务重新入队，把遗留为 running 的任务标记为 `failed: interrupted: server restarted while the task was running`。
- **进度回放 / 断线续传**：每个事件自增 `seq`。`GET /api/tasks/{id}/events?after_seq=N` 补发遗漏事件（写入或取消不丢）；`WS /ws/tasks/{task_id}?after_seq=N` 先发 task 快照、重放 `seq > N` 的事件，再推送实时事件，收到终态后关闭。
- **预算熔断（R7）**：runner 每阶段 `ctx.emit("cost", cost_usd, step_costs)`，manager 更新任务成本；若 `cost_usd > budget_usd` 抛 `BudgetExceededError`，任务以 `failed` 结束并记录原因。
- **超时**：`asyncio.wait_for(runner, timeout_s)`（默认 `TASK_TIMEOUT_S=1800`，可按任务覆盖），超时任务失败并记录 `timeout after Ns`。
- **可观测**：事件日志包含 status / stage / cost / sources / log（gpt-researcher 原本推给 WebSocket 的每一条消息由 `TaskEventSocket` 适配为 `log` 事件，`kind` 保留原始类型，`output` 截断 4000 字符避免日志爆炸）/ fact_check，以及错误事件；`step_costs` 分阶段记账。
- 终态事件先于任务行状态落库：**读到终态 status 时，事件流一定已经以该终态事件结尾**（无半写状态）。

### 1.3 新增 HTTP / WS 接口

| 方法 | 路径 | 说明 |
|---|---|---|
| POST | `/api/tasks` | 创建任务（202）。请求：`query`(或 `task`)、`report_type`、`report_source`、`tone`、`source_urls`、`document_urls`、`query_domains`、`headers`、`budget_usd`、`timeout_s`、`max_attempts`、`fact_check`(默认 true) |
| GET | `/api/tasks?status=&limit=` | 任务列表（新→旧） |
| GET | `/api/tasks/{id}` | 任务详情（含 `fact_check`、`step_costs`、`sources`） |
| GET | `/api/tasks/{id}/events?after_seq=&limit=` | 事件重放 |
| POST | `/api/tasks/{id}/cancel` | 取消（queued/running 均可；已终态原样返回） |
| POST | `/api/tasks/{id}/retry` | 重试（仅 failed/cancelled；超 max_attempts 返回 409） |
| WS | `/ws/tasks/{id}?after_seq=N` | 快照 `{"type":"task"}` → `{"type":"event","event":{...}}` → 终态后关闭；15s 无事件发 `{"type":"heartbeat"}` |

事件 payload 示例：

```json
{"type": "stage", "payload": {"stage": "fact_checking", "progress": 0.9}}
{"type": "cost",  "payload": {"cost_usd": 0.031, "step_costs": {"research": 0.003, "report_writing": 0.018, "fact_check": 0.006}}}
{"type": "fact_check", "payload": {"summary": {...}}}
{"type": "status", "payload": {"status": "succeeded", "progress": 1.0, "stage": "completed", "report_id": "<task_id>"}}
```

任务成功后报告写入 `reports` 表（id = 任务 id），可直接用已有 `/api/reports/{id}` 读取，也自动出现在原前端的报告列表里。

---

## 二、引用校验 Agent（R4）

`gpt_researcher/skills/fact_check.py`：

1. **抽取 claim**：去掉 References/参考文献 段；按行、再按句切分（`.!?` 需后跟空白才切，中文 `。！？` 直接切，避免切断 URL）；识别两种常见引用写法：
   - 句内：`结论（[1](url)）。`
   - 句尾：`Claim. [Source](url)`（绑定到同一行前一句）
   所有 markdown 链接都算引用（**指向未收集 URL 的链接会保留并判为 `unverifiable`**，可暴露"编造引用"）；裸 URL 只有命中已收集来源才算引用。
2. **证据定位**：从 `researcher.context`（`Source: <url>\nTitle:...\nContent:...` 块）与 `research_sources` 构建 `{url: 文本}`；按词/中文字符重叠挑与原句最相关的 4 句作为证据片段（≤1200 字）。
3. **LLM-as-judge**：fast 模型（`cfg.fast_llm_*`）对每条 (claim, 来源) 输出严格 JSON：`verdict ∈ {supported, partial, unsupported}`、`confidence`、`reason`、`evidence`；解析用 `parse_json_markdown + json_repair` 容错。
4. **有界与降级**：`FACT_CHECK_MAX_CLAIMS`(25)、`FACT_CHECK_CONCURRENCY`(3)、`FACT_CHECK_TIMEOUT`(90s)；来源缺失 → 不调 LLM 直接 `unverifiable`；调用异常/超时/JSON 不可解析 → `unverifiable`，**不会让研究任务失败**。判定费用通过 `researcher.add_costs` 记到 `step_costs["fact_check"]`。
5. **输出**：

```json
{
  "summary": {
    "total_claims_in_report": 8, "checked_claims": 8, "skipped_claims": 0,
    "supported": 3, "partial": 0, "unsupported": 5, "unverifiable": 0,
    "claims_fully_supported": 3, "claims_needing_review": [2,3,4,6,7],
    "support_rate": 0.375, "avg_confidence": 0.956,
    "model": "ollama:qwen2.5:3b", "cost_usd": 0.0168, "elapsed_ms": 4740
  },
  "claims": [
    {"id": 1, "claim": "...", "verdict": "supported",
     "citations": [{"url": "...", "verdict": "supported", "confidence": 0.95,
                    "reason": "...", "evidence": "..."}]}
  ]
}
```
   claim 级 verdict 取所有引用中最差的一档；`support_rate = (supported + 0.5*partial) / 有判定结果的引用数`。

**接入点**：
- `GPTResearcher.verify_citations(report)` 可单独调用；`cfg.fact_check=True`（环境变量 `FACT_CHECK=true`）时 `write_report()` 末尾自动执行，结果存 `researcher.fact_check_result`。
- 任务 API 默认 `fact_check=true`：runner 在 `writing` 之后进入 `fact_checking` 阶段（progress 0.9），结果写入任务行 `research_tasks.fact_check`，并产生 `fact_check` 事件。
- 已知限制：是否产生 claim 取决于模型是否在正文中输出内联引用（3B 小模型有时只写参考文献列表，此时 `checked_claims=0`）。

---

## 三、Tauri 2 桌面客户端（R8）

目录：`client/`（Vite + Vue 3 + TypeScript），`client/src-tauri/`（Rust，Tauri 2）。

功能：
- 后端地址可配置并持久化（`localStorage`）；顶栏连接状态（每 4s 轮询任务列表）。
- 新建研究任务：query、report_type、report_source、tone、预算上限、最大尝试次数、是否引用校验。
- 任务侧栏：状态徽标、进度条、成本、尝试次数；点击切换任务。
- 任务详情：阶段步骤条（research → writing → fact_checking → finalizing → completed）、进度条、错误原因、分项成本；取消 / 重试按钮（遵守 `max_attempts`）。
- **实时事件流**：`TaskStream`（`src/api.ts`）连 `WS /ws/tasks/{id}?after_seq=<lastSeq>`，断线指数退避重连并携带 lastSeq 续传（服务端重放遗漏事件）；终态后自动关闭。
- 三个标签页：报告（marked + DOMPurify 渲染，链接新窗口打开）、引用校验（统计卡片 + 每条 claim 的 verdict 徽标、置信度、理由、证据片段）、事件日志（status/stage/cost/log/...）。
- **本地 SQLite 历史**：`tauri-plugin-sql`，表 `history(task_id PK, query, status, task_json, report_json, saved_at)`；任务终态/取消自动 upsert；侧栏"本地历史"可离线查看报告与引用校验结果，可删除；浏览器预览时降级 localStorage。
- **托盘 + 通知**：Rust 侧 `TrayIconBuilder`（显示主窗口/退出，左键托盘图标显示窗口，关闭窗口改为隐藏到托盘继续跑任务）；前端 `tauri-plugin-notification` 在任务终态时发桌面通知。
- **导出**：`tauri-plugin-dialog` 选保存路径 → Rust 命令 `write_text_file(path, content)` 写 `.md`（含可选的引用校验结果附录）；另有复制 Markdown。

运行：
```bash
# 1) 先启动后端（见下文"本地运行"）
cd client
npm install                      # .npmrc 已指向 npmmirror
npm run tauri dev                # 开发（Vite :1420 + Tauri 窗口）
npm run tauri build -- --no-bundle   # 只编译二进制（release 在 src-tauri/target/release/gptr-desktop）
```
Rust 依赖走 `src-tauri/.cargo/config.toml` 里的 rsproxy 镜像；Linux 需要 `webkit2gtk-4.1`、`gtk3`、`libsoup-3.0`（本机已装）。
注意：`capabilities/default.json` 仅授予 `core:default`、`sql:default` + `sql:allow-execute`（sql 插件默认只含 load/select/close，不含写库）、`dialog:default`、`notification:default`；`write_text_file` 是自定义命令，不开放任意文件系统插件权限。

---

## 四、本地运行（无 DeepSeek key 时用本机 ollama + 离线检索桩）

```bash
cd <repo>
source .venv/bin/activate
# 模拟搜索（custom retriever 协议：GET /search?query=... -> [{url,title,raw_content}]）
python scripts/mock_search.py &                       # :8765
export RETRIEVER=custom RETRIEVER_ENDPOINT=http://127.0.0.1:8765/search
export FAST_LLM=ollama:qwen2.5:3b SMART_LLM=ollama:qwen2.5:3b STRATEGIC_LLM=ollama:qwen2.5:3b
export CONTEXT_FILTER=keyword CURATE_SOURCES=false TOTAL_WORDS=350 LANGUAGE=chinese VERBOSE=false
export PYTHONPATH=backend
uvicorn server.app:app --host 127.0.0.1 --port 8000
```
- 换 DeepSeek（两种写法都行，代码不用改）：
  - `DEEPSEEK_API_KEY=sk-... FAST_LLM=deepseek:deepseek-chat SMART_LLM=deepseek:deepseek-chat STRATEGIC_LLM=deepseek:deepseek-chat`（走内置 `deepseek` provider）；
  - 或 `OPENAI_BASE_URL=https://api.deepseek.com/v1 OPENAI_API_KEY=sk-... FAST_LLM=openai:deepseek-chat SMART_LLM=openai:deepseek-chat STRATEGIC_LLM=openai:deepseek-chat`。
  - 实测一条 `research_report`（TOTAL_WORDS=600，中文）：18.7s，成本 ~$0.107（report_writing $0.044 + fact_check $0.058），报告 4932 字符 / 29 个内联引用，引用校验 17 条（10 支持 / 10 部分 / 4 不支持，support_rate 0.625）。
- 环境变量：`DATABASE_URL`、`TASK_WORKERS`、`TASK_TIMEOUT_S`、`FACT_CHECK*`、`REPORT_STORE_PATH`（旧 JSON 路径，仅用于首次导入）。
- 纯 Python 冒烟：`python scripts/smoke_local.py`（需先启动 mock_search）。

测试：
```bash
uv pip install pytest pytest-asyncio aiosqlite greenlet   # 若 venv 里还没有
python -m pytest tests/backend/test_task_engine.py tests/test_fact_check.py -q
```
- 新增测试 21 个：report_store 读写/旧 JSON 导入、任务成功/失败/取消（queued 与 running）/重试上限/预算熔断/超时/实时订阅/重启恢复/取消竞态、引用抽取/证据选择/verifier 判定汇总/超时降级/超上限截断/无引用空结果。
- 坑：测试里必须 `await database.dispose()`（fixture 已做），否则 aiosqlite 的非 daemon 线程会让 pytest 进程在打印结果后挂住不退。

---

## 五、面试可讲的三个点

1. **取消竞态**：`cancel()` 可能落在"DB 已置 running、handle 尚未登记"的窗口；通过"抢占后先登记 handle 再让出事件循环" + 终态写入前检查状态 + 终态事件先于状态落库，保证不会把已取消任务覆盖成 failed/succeeded，也不会出现"状态已终态但事件流缺失终止事件"。
2. **断线续传**：事件 `seq` 单调递增并持久化，WS 重连携带 `after_seq`，服务端先补历史再推实时；客户端无需关心网络抖动。
3. **带证据的引用校验**：不重跑检索、直接复用已收集来源按重叠选证据；有界并发/超时/上限，失败降级为 unverifiable；`support_rate` 可量化，客户端的每条 claim 徽标让"幻觉引用"可定位。
