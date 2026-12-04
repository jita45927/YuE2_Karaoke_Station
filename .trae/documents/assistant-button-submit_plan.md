# 助手生成改为「按钮提交」实施计划

## 背景与目标

用户反馈：把提交生成歌曲的权限交给助手总会出各种 bug（用过时歌词、错误参数、擅自提交等）。要求**完全剥夺助手的提交权限**，改为：

- 助手只负责准备并展示一套生成参数（提案），在对话界面渲染一个「开始生成」按钮；
- 用户点击按钮后，前端自查参数（展示给用户核对），确认无误后才真正调用后端创建生成任务；
- 用户若不点击按钮、而是继续提出修改或新想法，对话正常继续，旧提案按钮随之失效。

核心原则：**任何情况下，助手（LLM 工具调用）都不得创建生成任务；只有用户的按钮点击能建任务。**

## 仓库研究结论

### 现有链路
- 助手通过 SSE 流式输出。`generate_music` / `regenerate_song` 工具在 `backend/app/assistant_tools.py` 的 `_generate` / `_regenerate` 中校验参数后直接调用 `ctx.jobs.create(...)` / `ctx.jobs.regenerate(...)` 建任务（[assistant_tools.py L509-600](file:///d:/project/YuE2_Karaoke_Station/backend/app/assistant_tools.py)）。
- 已存在「不提交、等确认」的雏形：`lyrics_only` 或非明确生成时，工具返回 `state: "confirmation_required"`，前端 `toolViewState.ts` 把它渲染成「待确认 + 可用确认词」文本（[toolViewState.ts L51, L137-140, L206](file:///d:/project/YuE2_Karaoke_Station/frontend/src/lib/toolViewState.ts)），用户靠**打字**确认词触发下一轮建任务。
- 前端 `ChatPanel.svelte` 的 `processEvent` 消费 `tool.start / tool.complete / tool.error / generation.updated`，并用 `fetchGenerationJobs` 每 2s 轮询任务状态来驱动工具行实时展示（[ChatPanel.svelte L186-272, L90-121](file:///d:/project/YuE2_Karaoke_Station/frontend/src/lib/ChatPanel.svelte)）。
- 后端已有不经过助手的直建任务 REST 入口：`POST /api/generation/jobs`（[main.py L197-199](file:///d:/project/YuE2_Karaoke_Station/backend/app/main.py)）和 `POST /api/songs/{song_id}/regenerate`（[main.py L235-244](file:///d:/project/YuE2_Karaoke_Station/backend/app/main.py)）。但它们直连 `jobs.create`，**不跑歌词来源自审**（自审逻辑在助手工具层 `_audit_lyrics_payload`）。
- 工具记录持久化：`assistant_service.stream()` 构造的 `tool_records` 只存 `tool_call_id / tool / status / detail / job_id`（[assistant_service.py L618-626](file:///d:/project/YuE2_Karaoke_Station/backend/app/assistant_service.py)），`conversation_store.append_assistant` 原样落盘（[conversation_store.py L199-200](file:///d:/project/YuE2_Karaoke_Station/backend/app/conversation_store.py)），不存完整 output/提案 → 刷新页面后提案参数丢失，按钮无法复用。

### 关键决策点（待用户确认）
1. **「自查参数」的交互形态**：采用「提案卡片内联展示只读参数摘要（歌名 / 风格 / 歌词行数 / 时长 / BPM / seed）+ 单个『开始生成』按钮，点击即提交」。不弹二次确认模态框，保持简单。如需「点击→弹窗再确认」的二次确认，可在后续小步加上——本计划默认不加。
2. **点击提交时是否重新跑歌词来源自审**：是。提交端点会复用 `_audit_lyrics_payload` 重新核对 `lyrics_from_song` 的最新 LRC，防止用户在提案展示后、点击前改过 LRC 导致提交旧词。
3. **刷新页面后的按钮**：把提案参数持久化进工具记录，刷新后旧提案按钮仍可点击；若提案已被新对话轮次取代，则显示为已失效不可点。

## 涉及文件与改动

### 后端
- `backend/app/assistant_tools.py`
  - 新增 `_build_generation_payload(args, ctx) -> CreateGenerationJobRequest`：抽出「setdefaults → 固定 duration=300 → 歌词来源自审 `_audit_lyrics_payload` → 纯器乐校验 → `model_validate`」这段，供「准备提案」和「点击提交」复用，避免逻辑分叉。
  - `_generate`：移除 `ctx.jobs.create` 与 `_emit_job`、`ctx.generation_job` 赋值；移除 `explicit_generation` 硬拒绝（工具不再建任务，误触也只出按钮无害）；保留 `lyrics_only` 拒绝（用户只要歌词时不出按钮）；保留全部参数校验（非法则 ToolError，让助手修正后再出有效提案）。最终返回 `state: "confirmation_required"` + `proposal`（含 `type:"generate"`、`params`=校验后的完整参数、`audit`、`summary`）+ `confirm_words:["开始生成"]` + `note`。
  - `_regenerate`：同理移除 `ctx.jobs.regenerate`，返回 `type:"regenerate"` 提案（`song_id` + `params` overrides + audit + summary）。
  - 确认 `_apply_contract` 不剥离 `proposal / state / confirm_words` 字段（实现时核对，必要时放行）。
- `backend/app/assistant_service.py`
  - 新增 `submit_generation_proposal(proposal: dict) -> GenerationJob`：按 type 分流，构造带 `library/archive/jobs` 的最小 ToolContext，复用 `_build_generation_payload` 重新校验+自审，然后 `jobs.create` 或 `jobs.regenerate`；返回 job。
  - `stream()` 中 `tool_records.append(...)` 增加 `"state"`、`"proposal"` 字段，使提案可持久化、刷新后可恢复。
  - 调整原「用户明确要求生成就强制调用 generate_music」的系统注入文案（[assistant_service.py L548-553](file:///d:/project/YuE2_Karaoke_Station/backend/app/assistant_service.py)）为「参数完整就调用 generate_music 展示生成方案按钮」。
  - 重写提示词常量：`PROMPT_TOOL_CONTRACT`、`PROMPT_GENERATION_STATE_MACHINE`、`PROMPT_PRE_SUBMIT_AUDIT`、`PROMPT_SELF_CHECK`，明确：助手绝不提交；`generate_music` 仅用于展示提案；参数齐全才调用；用户点按钮后才算提交；不得口头宣称已生成。
- `backend/app/main.py`
  - 新增路由 `POST /api/assistant/generate`，入参 `{ proposal: {...} }`，调用 `assistant.submit_generation_proposal`，返回 `GenerationJob`。（放助手路由组，与 chat 同域。）
- `backend/app/conversation_store.py`：无需改（已原样存 tool 字典）。

### 前端
- `frontend/src/lib/types.ts`：新增 `GenerationProposal` 类型；扩展助手工具记录的 hydrated 形状，允许 `state` / `proposal` 可选字段。
- `frontend/src/lib/assistantApi.ts`：新增 `submitGenerationProposal(proposal, override?)`，`POST /api/assistant/generate`，返回 job。
- `frontend/src/lib/toolViewState.ts`：`ToolDisplayState` 增加 `hasProposal: boolean`（`body.proposal` 存在且 tone 为 pending）；保持 `pending` 色调与 `confirmWords`。
- `frontend/src/lib/ChatPanel.svelte`（主要 UI 改动）：
  - `ToolView` 增加 `state?`、`proposal?`、`submitted?`、`submitting?` 字段；`tool.complete` 时把 `output.state` / `output.proposal` 存入。
  - 工具行模板：当提案就绪（`view.hasProposal`）且未提交、未被新轮次取代时，渲染参数摘要 + 「开始生成」按钮；点击 → 调 `submitGenerationProposal` → 成功后写回 `jobId`、标记 `submitted`、刷新任务列表（现有轮询接管实时状态）；失败则行内报错。
  - 失效规则：用户发送新消息（`send`）时，把所有未提交的旧提案标记为已取代，按钮置灰显示「对话已更新，请重新确认」；同一会话内仅最新一条未提交提案可点。
  - `hydrateMessages`：透传 `state` / `proposal`，刷新后恢复按钮；旧记录无提案时退化为原「待确认」文本。
  - 更新欢迎语与输入框 placeholder：从「说明确说生成才提交」改为「确认参数后点『开始生成』才会提交」。
- `frontend/src/lib/toolViewState.test.mjs`：补 `hasProposal` 用例。

## 实施步骤（依赖顺序）

1. **后端：抽出 `_build_generation_payload` 并改造 `_generate` / `_regenerate` 为只返回提案**（不建任务）。核对 `_apply_contract` 字段放行。
2. **后端：新增 `AssistantService.submit_generation_proposal` + `POST /api/assistant/generate` 路由**，复用步骤 1 的校验与自审后建任务。
3. **后端：`tool_records` 持久化 `state` / `proposal`**；提示词常量与 `stream()` 注入文案改写。
4. **前端：types / assistantApi / toolViewState 类型与提交函数**。
5. **前端：ChatPanel 提案卡片 + 按钮 + 提交 + 失效逻辑 + hydrate 恢复 + 文案**。
6. **测试：更新/新增后端单测**（见下）；前端 `npm run check` + `npm run build`。
7. **联调冒烟**：dev.ps1 启动，验证「提案→按钮→点击建任务」「不点击继续对话→旧按钮失效」「刷新后按钮恢复」。

## 测试与验证

- 后端 `pytest`：
  - 新增：`generate_music` 返回提案、不建任务（`jobs.list()` 不变）；`lyrics_from_song` 不一致时提案歌词已被自审校正；`regenerate_song` 返回提案不建任务；`POST /api/assistant/generate` 建任务成功且重新自审；工具记录含 `state/proposal`。
  - **必须更新现有断言建任务的旧测试**：`test_assistant.py` 中所有断言「助手调用 generate_music 后 `jobs.list()` 增长 / `generation.updated`」的用例，改为断言「返回提案、任务数不变」；提交动作改由新端点测试覆盖。实施前先 `grep` 枚举全部受影响用例。
- 前端：`npm run check`（svelte-check）零错误；`npm run build` 成功；`toolViewState.test.mjs` 新增用例通过；electron 既有测试不受影响（`npm run test:electron`）。
- 手动冒烟：覆盖三条主路径（点击提交 / 不点继续对话 / 刷新恢复）。

## 风险与对策

- **大量既有测试断言「助手建任务」会失败**：这是最大改动面。对策：实施第一步先跑一遍 `pytest` 收集全部失败用例清单，逐个改写成提案语义，不留绿皮测试。
- **LLM 在纯讨论阶段乱调 generate_music 产生多余按钮**：因工具不再建任务、不扣费，风险从「误提交」降为「界面多余按钮」。对策：提示词约束「参数齐全才调用」；多余按钮会被后续轮次自动失效。
- **用户连点两次按钮造成重复建任务**：对策：点击即置 `submitting` 禁用按钮，成功后置 `submitted`；前端 guard 阻止重复提交。后端可按 `(conversation_id, proposal 摘要)` 做轻量去重（可选，先不加）。
- **提案持久化导致会话 JSON 膨胀**：歌词通常 1–2KB，`tools[:20]` 已有上限，可接受；若单首歌词极大，`MAX_CONTENT` 不截断 tool 字段（仅截断 content），需确认不会爆盘——歌词体量远低于风险阈值，无需额外处理。
- **点击时重新自审静默改词**：若用户在提案后改了 LRC，提交歌词可能与展示的不一致。对策：提交成功后工具行展示实际任务的歌词行数（来自 job），用户可核对；如差异敏感可后续在按钮上加「歌词已更新」提示——本期不做。
