# 批量生成（购物车 + 串行队列）实施计划

## 1. 概要

在现有“单首提案 → 点击开始生成”的链路上增加批量能力：

- 助手仍逐首产出提案，提案卡新增「加入批次」。
- 右侧/底部出现「待生成批次」面板，可删除、核对后一次提交。
- 批量提交后，5～12 首歌共享同一个 `batch_id`，沿用现有任务队列串行执行。
- 聊天中的“确认”永远不自动提交，只有批量面板的按钮能提交。
- 完成后先用真实 DeepSeek 跑 20 轮对话模拟（拦截提交），再用本地算力真实生成 5 首 300 秒歌曲（歌词对齐走 CPU）。

## 2. 当前状态分析

### 2.1 提案与提交链路

- 助手工具 `generate_music` / `regenerate_song` 返回 `state=confirmation_required` + `proposal`，不登记任务。
- 前端 `ChatPanel.svelte` 在工具卡内渲染提案摘要与「开始生成」按钮。
- 点击后调用 `submitGenerationProposal()` → `POST /api/assistant/generate`。
- 后端 `AssistantService.submit_generation_proposal()` 校验提案并调用 `GenerationJobService.create()` / `regenerate()`。
- 提交成功后 `ConversationStore.mark_tool_submitted()` 回写工具记录，清空提案，刷新后不会重复出现按钮。
- 新消息发送时 `supersedePendingProposals()` 会把所有未提交提案标记失效（`superseded=true`），但提案对象仍保留在消息里。

### 2.2 任务队列

- `GenerationJobService._next_job()` 每个 provider（local / runninghub）同时只取一个任务：优先 `running`，否则取 `created_at` 最早的 `queued`。
- 因此一次性创建多个 `queued` 任务天然是串行执行，但顺序完全依赖 `created_at`。
- `cancel()` 支持直接取消 `queued` 任务；`delete()` 可删除排队任务。
- 任务持久化在 `data/jobs.json`，新增字段有默认值即可兼容旧数据。

### 2.3 前端任务状态

- `ChatPanel.svelte` 的 `refreshJobsNow()` 会拉取全部任务并保存在 `jobs`，工具卡通过 `toolViewState()` 显示实时状态。
- 当前一次只提交一首，没有批次分组、进度汇总或批量取消。

### 2.4 环境

- `data/settings.json`：`generation_engine=local`，`alignment.compute_device=cpu`，本地模型已存在。
- 安装版配置了 DeepSeek LLM，可在测试时只读取其 `llm` 配置，不打印密钥。
- 真实 5 首测试使用 `npm run dev` 的开发后端与前端，不污染安装版数据目录。

## 3. 设计决策

1. **购物车快照**：加入批次时保存 `{toolId, messageId, proposal}` 快照；之后对话继续、提案被 `superseded` 也不影响已加入的批次项。
2. **批次标识**：前端生成 UUID 作为 `batch_id`，随请求发送；后端按 `batch_id` 幂等，重复点击返回同一批任务。
3. **原子校验**：先校验全部提案，任何一首不合法就返回 400 并指出第几首，不创建任何任务。
4. **顺序创建**：校验通过后按批次顺序逐首 `jobs.create()`，任务带 `batch_id / batch_index / batch_size`；现有队列串行执行。
5. **失败隔离**：单首失败不阻塞后续歌曲；批次状态由任务状态派生，不新增独立状态机。
6. **不做的事**：不做 GPU 并行、不做聊天自动提交、不做跨设备/跨重启的未提交购物车持久化。
7. **批次进度**：前端直接按 `jobs` 里的 `batch_id` 分组展示；刷新后仍能看到已提交批次。

## 4. 实施步骤

### 步骤 0：创建分支

```powershell
git switch -c feature/batch-generation
```

从当前 `feature/lyrics-align-interlude-start` 最新提交拉出；不改安装版数据目录。

### 步骤 1：后端任务模型与队列（`backend/app/models.py`、`backend/app/job_service.py`）

1. `GenerationJob` 增加可选字段：
   - `batch_id: str | None = None`
   - `batch_index: int | None = None`
   - `batch_size: int | None = None`
2. `GenerationJobService.create()` 增加关键字参数：
   - `batch_id=None, batch_index=None, batch_size=None`
   - `_new_job()` 写入这三个字段。
3. `GenerationJobService.regenerate()` 同样接受并透传批次字段。
4. `_next_job()` 的排序改为：
   - 先按 `created_at`，相同时按 `batch_index or 0`，再按 `id`，保证同一批次顺序稳定。
5. 新增：
   - `list_batch(batch_id) -> list[GenerationJob]`：按 `batch_index` 排序。
   - `cancel_pending_batch(batch_id) -> list[GenerationJob]`：只取消 `queued` 项，返回最新任务列表。
6. `jobs.json` 旧记录因字段有默认值可直接加载。

### 步骤 2：助手批量提交（`backend/app/assistant_service.py`）

1. 从 `submit_generation_proposal()` 中抽出“校验并解析”逻辑：
   - `_resolve_submission(proposal, conversation_id, tool_call_id)`
   - 返回 `("generate", CreateGenerationJobRequest)` 或 `("regenerate", song_id, overrides)`。
   - 单首提交保持现有行为：解析 → 创建 → `_mark_tool_submitted()`。
2. 新增 `submit_generation_batch(items, batch_id)`：
   - `items` 为 `[{proposal, conversation_id, tool_call_id}]`，数量限制 1～20。
   - 若 `jobs.list_batch(batch_id)` 非空，直接按顺序返回（幂等）。
   - 逐项解析，收集错误；任一失败抛 `AssistantError("第 N 首：...")`，不创建任务。
   - 同一批次内 `request_id` 重复时报错。
   - 全部通过后按顺序创建，写入 `batch_id/batch_index/batch_size`。
   - 创建过程中若异常，回滚已创建任务（`jobs.delete()`），再抛出错误。
   - 每项创建成功后调用 `_mark_tool_submitted()`（有 `conversation_id/tool_call_id` 时）。
   - 返回 `[(tool_call_id, job), ...]`。
3. `batch_id` 校验：`^[A-Za-z0-9._:-]{8,64}$`，不合法或缺失时由服务端生成 `batch-<uuid>`。

### 步骤 3：后端 API（`backend/app/main.py`）

新增模型：

```python
class BatchProposalItem(BaseModel):
    proposal: dict
    conversation_id: str | None = None
    tool_call_id: str | None = None


class AssistantBatchRequest(BaseModel):
    batch_id: str | None = None
    items: list[BatchProposalItem]
```

新增路由：

- `POST /api/generation/batches`
  - 请求：`{batch_id?, items: [...]}`
  - 成功：`{"batch_id": "...", "items": [{"tool_call_id": "...", "job": GenerationJob}]}`
  - `AssistantError` → 400；`JobConflictError` → 409。
- `POST /api/generation/batches/{batch_id}/cancel`
  - 取消该批次所有 `queued` 任务，返回 `{"batch_id": "...", "jobs": [...]}`。

### 步骤 4：前端类型与 API（`frontend/src/lib/types.ts`、`assistantApi.ts`）

1. `GenerationJob` 增加 `batch_id / batch_index / batch_size`（可空）。
2. 新增：

```ts
export interface GenerationBatchItemResult {
  tool_call_id: string | null;
  job: GenerationJob;
}
export interface GenerationBatchResult {
  batch_id: string;
  items: GenerationBatchItemResult[];
}
```

3. `assistantApi.ts` 新增：
   - `submitGenerationBatch(batchId, items, options)`
   - `cancelGenerationBatch(batchId, options)`
   - 复用现有 `backendFetch/responseError`。

### 步骤 5：前端批量 UI（`frontend/src/lib/ChatPanel.svelte`）

1. `ToolView` 增加 `batched?: boolean`。
2. 新增状态：

```ts
interface BatchItem { toolId: string; messageId: string; proposal: GenerationProposal }
let batchItems: BatchItem[] = [];
let batchSubmitting = false;
let batchError = '';
let batchOpen = true;
```

3. `addToBatch(toolId)` / `removeFromBatch(toolId)`：
   - 已提交、已失效、已加入的提案不可重复加入。
   - 加入后 `tool.batched = true`，按钮文字变「已加入批次」。
4. `submitBatch()`：
   - 生成 UUID（复用 `requestId()`）。
   - 调 `submitGenerationBatch()`；成功后按返回顺序把每个 tool 标记为 `submitted`、写入 `jobId`、清空 `proposal`。
   - 清空 `batchItems`，刷新任务列表；失败保留批次项并显示 `batchError`。
5. 提案卡按钮区：
   - 主按钮「开始生成」保持不变。
   - 次按钮「加入批次」；`superseded` 或 `submitted` 时禁用。
6. 批次面板（表单上方，`batchItems.length > 0` 时显示）：
   - 每项显示歌名、风格、歌词行数、时长、移除按钮。
   - 底部「全部加入队列（N）」+「清空」。
   - 提示：串行执行、提交前不会创建任务。
7. 已提交批次进度：
   - 从 `jobs` 按 `batch_id` 分组，展示最近 3 个批次：
     - 进度：`succeeded / total`
     - 状态汇总：排队 N、运行 1、失败 N
     - 「取消未开始项」按钮（仅当存在 queued）。
   - 数据全部来自 `jobs`，刷新后可恢复。
8. 更新空态和输入框提示：说明可加入批次后一次提交。
9. 样式沿用 `.proposal-card` 的边框、圆角、字号；新增 `.batch-panel`、`.batch-item`、`.batch-actions`。

### 步骤 6：后端测试（新增 `backend/tests/test_batch_generation.py`）

使用现有 `test_assistant` 的 FakeLlm / generation_call 与 `test_jobs` 的 FakeClient、`job_body`：

1. `test_batch_creates_queued_jobs_with_batch_fields`：3 首 → 3 个任务，`batch_id` 相同，`batch_index` 0/1/2，`batch_size=3`。
2. `test_batch_is_idempotent_by_batch_id`：同一 `batch_id` 再次提交 → 任务数不变。
3. `test_batch_invalid_item_creates_nothing`：第 2 首参数不合法 → 400，任务数 0。
4. `test_batch_duplicate_tool_call_does_not_duplicate_job`：同一 `tool_call_id` 两次 → 1 个任务。
5. `test_batch_cancel_pending_only_cancels_queued`：取消后 queued 变 cancelled，running 不受影响。
6. TestClient 覆盖两个新路由的请求/响应结构。

### 步骤 7：真实 DeepSeek 20 轮模拟（新增 `backend/tools/batch_live_sim.py`）

目的：验证真实模型在多首连发下的工具调用与批量入队前的对话体验；**只拦截，不登记任务、不提交 RunningHub**。

1. 脚本参数：
   - `--settings-from <path>`：从安装版 `data/settings.json` 读取 `llm` 配置（不打印密钥）。
   - `--out data/eval-reports/batch-live-sim-<stamp>.json`。
2. 使用 `AssistantHarness` + 真实 `OpenAICompatibleClient`，`click_mode="intercept"`，单一会话 20 轮：
   - 第 1 轮：5 首不同风格/语言/人声的生成请求。
   - 第 2～8 轮：逐首「下一首 / 继续 / 这个可以 / 没看到按钮」。
   - 第 9～14 轮：改风格、换人声、歌词预览、问歌名、帮助问题。
   - 第 15～20 轮：拒绝生成、伪报提交、取消、停止播放、闲聊、收尾。
3. 报告记录每轮：用户文本、助手文本、工具调用、`tool_choice`、提案、是否触发催工具/更正。
4. 硬性断言：
   - `new_jobs == 0`
   - `runninghub_submit_calls == 0`
   - 明确生成轮次必须出现 `generate_music` 提案或受控错误
   - 不得出现“已提交/任务号”类伪造
5. 同步修复 `backend/tools/assistant_regression.py` 的 `TimedClient.stream()`：把 `tool_choice` 透传给 `inner.stream()`（当前遗漏，会导致强制调用在真实回归中失效）。

### 步骤 8：5 首真实本地测试（界面批量流程 + DeepSeek）

前置检查：

1. 关闭安装版应用或确认其任务队列已空、本地引擎已释放显存，避免争抢 GPU。
2. 开发后端使用仓库 `data`（已有本地模型）；备份 `data/settings.json`。
3. 将 `llm` 配置切到 DeepSeek（从安装版配置读取或设置界面填写，不打印密钥）。
4. 确认 `alignment.compute_device=cpu`、`generation_engine=local`。
5. 确认磁盘可用空间足够容纳 5 首 300 秒歌曲。

执行：

1. `npm run dev` 启动前后端与 Electron，打开 `http://127.0.0.1:5173`。
2. 通过浏览器自动化或界面操作，在同一个会话里逐首让助手出提案（5 首，风格/语言/人声不同，明确 300 秒），每首点「加入批次」。
3. 提交前确认任务列表没有新增任务。
4. 打开批次面板，确认 5 项，点「全部加入队列」，再确认。
5. 轮询 `/api/generation/jobs` 直到 5 个任务全部终态：
   - 同一时刻最多 1 个 `running`
   - 按 `batch_index` 顺序执行
   - 每首 `request.duration_seconds=300`
   - 成功项音频文件存在、歌曲状态 ready
   - 歌词对齐 backend 为 CPU
6. 报告写入 `data/eval-reports/batch-generation-real-<stamp>.md/json`。
7. 恢复 `data/settings.json` 备份；测试歌曲保留在仓库 data 供试听，除非用户要求删除。

## 5. 验证标准

- 后端全量测试通过（现有 380 项 + 新增批次用例）。
- 前端 `npm run check` 0 errors / 0 warnings。
- 20 轮真实 DeepSeek 模拟：0 任务、0 RunningHub 提交、提案与工具调用符合预期。
- 5 首真实测试：1 次批量提交、5 个任务共享同一 `batch_id`、严格串行、无重复任务、音频与歌词齐备。

## 6. 假设与决策

- 批量面板是“确认入队”，不是“盲生成”；每首提案参数在加入前仍可见。
- 批次项只保存在当前会话内存；刷新后未提交的购物车会丢失，已提交批次可从任务列表恢复显示。
- 批次上限 20 首；当前场景 5～12 首足够。
- 单首失败不阻塞后续，批次不引入独立状态机。
- 复用现有串行队列，不修改引擎并发模型。
- 真实测试用 300 秒/首、CPU 对齐；不再额外打包安装包，使用开发模式验证。

## 7. 风险

- 5×300 秒本地生成耗时较长，测试期间需保持机器不休眠；提供“取消未开始项”避免误排队。
- 开发后端与安装版同时占用 GPU 会 OOM；测试前必须确认安装版引擎已释放。
- DeepSeek 真实调用会消耗少量 token；20 轮模拟严格拦截提交。
- 批次创建中途失败需要回滚，已通过逐项创建 + `jobs.delete()` 处理。
