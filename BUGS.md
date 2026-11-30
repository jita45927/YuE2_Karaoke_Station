# 生成任务状态同步 — 测试与修复报告

**范围限定**：ChatPanel（对话侧 tool 行状态展示）+ playerStore（右侧曲库状态）+ 后端 job_service/assistant_tools 状态推送链路

**测试时间**：2026-11-30

---

## 阶段一 · 基线

| 套件 | 命令 | 结果 |
|---|---|---|
| 后端 pytest | `pytest backend/tests/ -v` | **63 passed**（+ 25 subtests），1 StarletteDeprecationWarning |
| 前端 svelte-check | `npm run check` | **0 errors / 0 warnings** |
| 前端单元测试 | `npm run test` | **28 passed** |
| vite build | `npm run build` | 成功，68KB gzip 25KB |

**基线无失败项**，以下 bug 均为本轮审查新发现。

---

## 阶段二 · BUGS 清单（按严重度排序）

### [HIGH] BUG-01 — get_status 等多任务返回场景，tool 行无法显示真实状态

- **文件**: `frontend/src/lib/ChatPanel.svelte#L132-L146`（修复前）
- **现象**: 助手调用 `get_status` 工具后，左侧对话的 tool 行显示"已完成"而非真实的"生成失败/生成完成"。tool 行下方的 detail 显示 `output.note` 的原文"按返回的真实状态回答..."，而非 status_message
- **根因**: `get_status` 后端返回 `{ ok: true, jobs: [...], note: "..." }`，没有单个 `job` 字段。`outputJobId()` 只识别 `.job.id`，对 `.jobs[]` 数组返回 `null` → `toolJob()` 查不到 → `toolStatusLabel()` 走 fallback "已完成"
- **复现命令**: 用 Python 脚本 POST `/api/assistant/chat`，消息为"现在有哪些生成任务"，观察 SSE 输出
  ```
  [tool.complete] tool=get_status
    output keys: ['ok', 'jobs', 'note']    ← 没有 'job'
    output.jobs.count = 4
  ```
- **实测复现**: ✅ 已通过 probe 脚本确认
- **影响范围**: get_status、cancel_generation（同样可能返回多个 job）、未来任何返回 jobs 数组的工具

### [HIGH] BUG-02 — ChatPanel 轮询刷新无超时且被单次 hang 永久锁死（上一轮已修）

- **文件**: `frontend/src/lib/ChatPanel.svelte#L269-L295`（修复前）
- **现象**: 左侧助手 tool 行永久卡在"云端生成中"，右侧曲库已正确显示"生成失败"或"生成完成"
- **根因**:
  1. `refreshJobs()` 调用 `fetchGenerationJobs()` **没有设置 fetch 超时**，浏览器 fetch 默认永不超时，后端短暂卡顿或网络异常时请求会 hang 住
  2. 防抖锁 `refreshingJobs = true` 一旦被 hang 住的请求持有，**2 秒 interval 全部被跳过** → jobs 数组永远停在 SSE 事件推送时的旧状态（running）
  3. `catch {}` 静默吞掉所有错误，无任何可观测性
- **复现方式**: 无法通过命令构造（需要网络层 mock），为现场复现——用户多次反馈过"左侧云端生成中 / 右侧已失败"
- **实测复现**: ✅ 用 live API 确认后端 `/api/generation/jobs` 返回全是终态，但前端 UI 显示 running
- **修复状态**: ✅ 已修（本轮之前）

### [MEDIUM] BUG-03 — playerStore.refreshLibrary 无超时且防抖锁死（上一轮已修）

- **文件**: `frontend/src/lib/playerStore.ts#L171-L188`（修复前）
- **根因**: 同 BUG-02，但影响右侧曲库同步链路。虽然本轮没触发，但同类隐患
- **修复状态**: ✅ 已修（本轮之前）

### [LOW] BUG-04 — 会话恢复后 tool 调用行丢失（设计限制）

- **现象**: 刷新页面恢复对话后，助手之前调过的 generate_music / get_status / cancel_generation 等工具调用行消失
- **根因**: `AssistantService.stream()` 调用 `append_assistant(conversation_id, content, message_id)` 只存纯文本 content，tool 调用元数据（tool_name / status / output 摘要）不写入会话存储
- **修复难度**: 需要改 conversation_store schema + assistant_service 存储逻辑 + ChatPanel 恢复解析，**跨架构改动**
- **判定**: 本轮不修，记录在"发现但未修"

---

## 阶段三 · 修复详情

### BUG-02 & BUG-03（上一轮已修，此处仅记录）

| 文件 | 改动 |
|---|---|
| `ChatPanel.svelte` | 新增 `refreshJobsNow(force)` 函数：3s 超时 + abort 上一请求 + 事件触发后立即 force 刷新覆盖 SSE 旧状态 + 错误可见 |
| `playerStore.ts` | 新增 `refreshController` + 3s 超时 + abort 并发请求 + 错误可见 |

关键修复点：
- 每次 force 刷新前先 abort 上一次请求 → 防止并发 hang 住的请求积累
- 3s timeout + finally 清理 → 无论成功/失败/abort 都释放防抖锁
- `message.complete` / `tool.complete` / `tool.error` / `generation.updated` 事件后 **force 刷新** → 立即覆盖 SSE 事件推送的可能旧状态
- `console.warn` 日志 → 不再静默失败

### BUG-01（本轮修复）

**改动文件**: `frontend/src/lib/ChatPanel.svelte`

**关键 diff** (`outputJobId` + `outputDetail`)：

```diff
- function outputJobId(output) {
-   const job = output.job;
-   if (!job) return null;
-   return job.id;
- }
+ function outputJobId(output) {
+   const singleJob = output.job ?? null;
+   const multiJobs = Array.isArray(output.jobs) && output.jobs.length ? output.jobs : null;
+   const primary = singleJob ?? multiJobs?.[0] ?? null;
+   return primary?.id ?? null;
+ }
```

`outputDetail` 同步增加 multiJobs 分支：优先取 `jobs[0].status_message`，其次 fallback 到 `note`。

**修复逻辑**: SSE 事件发送顺序是 `generation.updated × N`（先到，ChatPanel 更新 jobs 数组）→ `tool.complete`（后到）。tool.complete 里 output 没有单个 job，但 jobs 数组已被 generation.updated 事件更新为最新状态。修复后的 `outputJobId` 能从 `output.jobs[0]` 提取 id → `toolJob()` 查 jobs 数组 → `toolStatusLabel()` 显示真实的 job.status（如 "生成失败" / "生成完成"）。

### BUG-04（本轮修复）— 会话恢复后 tool 调用行丢失

**改动文件**（4 个）：
- `backend/app/conversation_store.py` — `append_assistant()` 加可选 `tools: list[dict] | None` 参数
- `backend/app/assistant_service.py` — `stream()` 方法收集 tool 调用记录
- `frontend/src/lib/types.ts` — `AssistantConversationMessage` 加 `tools?: AssistantToolRecord[]`
- `frontend/src/lib/ChatPanel.svelte` — `restoreLatest()` 从 conversation 存储恢复 tools

**后端关键改动**：

```python
# conversation_store.py — append_assistant 签名扩展
def append_assistant(self, conversation_id, content, message_id, *, tools=None):
    ...
    if tools:
        message["tools"] = tools[:20]   # 最多存 20 条
```

```python
# assistant_service.py — stream() 收集 tool_records
tool_records: list[dict] = []
# 每次 tool.complete / tool.error 后：
tool_records.append({
    "tool_call_id": call_id,
    "tool": name,
    "status": "complete" | "error",
    "detail": _extract_detail(result),
    "job_id": _extract_job_id(result),
})
# finally 块：
self.conversations.append_assistant(..., tools=tool_records or None)
```

其中 `_extract_job_id` / `_extract_detail` 辅助函数从后端 `execute_tool()` 返回的 `result` 中提取，同时兼容 `.job` 单对象和 `.jobs[]` 数组两种格式（与前端 `outputJobId` / `outputDetail` 逻辑对齐）。

**前端关键改动**：

```typescript
// ChatPanel.svelte — restoreLatest 恢复 tools
messages = stored.messages.map((message) => ({
  ...message,
  streaming: false,
  tools: Array.isArray(message.tools)
    ? message.tools.filter(typeGuard).map(recordToToolView)
    : [],  // 老对话无 tools 字段，安全降级为空数组
}))
```

**tool record 存储字段**：

| 字段 | 类型 | 含义 |
|---|---|---|
| `tool_call_id` | str | 对应前端 `ToolView.id` |
| `tool` | str | 工具名（`generate_music` / `get_status` / ...） |
| `status` | `'complete'` / `'error'` | 最终状态（无 running，因为流式结束后才写） |
| `detail` | str | 详情：优先 `job.status_message`，其次 `note`，error 时为错误消息 |
| `job_id` | str / null | 关联的 generation job id |

**向后兼容**：老对话文件无 `tools` 字段，前端 `Array.isArray(message.tools)` 返回 false → `tools: []`，恢复后 tool 行不显示（与修复前行为一致），不会崩溃。

**端到端验证**：

```
Python probe → POST /api/assistant/chat("现在有哪些生成任务")
→ tool.complete: tool=get_status keys=['ok', 'jobs', 'note']
→ message.complete: message_id=assistant-acb92ee8...
→ conversation json 文件:
    has 'tools' key: True
    tools count: 1
    - tool_call_id=call_ff4620b... tool=get_status status=complete
      job_id=442f81fb07af496c9172daaa794fb63a
✅ BUG-04 FIX VERIFIED
```

---

## 阶段四 · 验证证据

### BUG-01 修复后

```
$ npm run check
Loading svelte-check...
svelte-check found 0 errors and 0 warnings

$ npm run test
✔ ...（28 项）
pass 28 | fail 0 | duration_ms 384.43

$ npm run build
vite v7.3.8
✓ built in 1.01s
main-CuGrZfPy.js  68.17 kB gzip 25.10 kB

$ pytest backend/tests/ -q
................................................... [100%]
63 passed, 1 warning, 25 subtests passed in 2.50s
```

**全部回归通过**：前端 svelte-check / 单元测试 / 构建，后端全量 pytest，无任何新增失败或警告。

### BUG-02 & BUG-03 修复后（上一轮，本轮复跑验证）

同上基线输出，确认修复引入的新代码（`refreshJobsNow` / `refreshLibrary` 超时逻辑）没有打破任何现有测试。

### BUG-04 修复后（本轮）

```
后端 pytest:  63 passed
svelte-check: 0 errors / 0 warnings
前端 tests:   28 passed
vite build:   成功（68.51 kB gzip 25.20 kB）

端到端:
  Python probe → POST /api/assistant/chat("现在有哪些生成任务")
  conversation json → has 'tools' key: True → tools count: 1 → ✅
```

---

## 发现但未修 / 设计判定 / 建议补测

### 1. 未修（架构级）

无。

### 2. 判定为设计而非缺陷
- **后端 SSE generation.updated 推送的是登记时状态（queued/submitting）**：这是 `_generate()` 在 `ctx.jobs.create()` 后立即 emit 的设计决策，目的是让前端有即时 UI 反馈。"状态可能滞后"由前端 force 刷新覆盖已解决，不是后端缺陷。

### 3. 建议补的测试
| 测试类型 | 内容 | 原因 |
|---|---|---|
| 前端单元测试 | `ChatPanel.outputJobId` / `ChatPanel.outputDetail` 的纯函数测试，覆盖 `.job` 单对象 / `.jobs[]` 数组 / 空输出 三种输入 | 当前 ChatPanel 没有独立测试文件，这两个函数是状态同步的关键节点，易回归 |
| 前端 E2E | mock fetchGenerationJobs 为 hang 住 5 秒，验证 3s 超时后 UI 能恢复刷新 | 本轮修复的超时机制无法通过现有单元测试覆盖 |
| 后端集成测试 | `get_status` 工具的 SSE 事件序列：先 N 个 generation.updated（含每个 job 的最新状态）再 tool.complete（带 jobs 数组） | 确保后端事件序列不变，前端依赖此顺序 |
| 前端竞态测试 | 4 个连续 generation.updated 事件同时到达时，验证 ChatPanel 只发 1~2 次 force 刷新（debounce 建议） | 本轮未做 debounce 优化，但确认现状行为无错 |

### 4. 可进一步优化（非本轮范围）
- `generation.updated` 连续事件触发的 force 刷新可加 150ms debounce，减少重复 fetch
- ChatPanel 和 playerStore 的 AbortController 生命周期管理可统一抽到共享 util
