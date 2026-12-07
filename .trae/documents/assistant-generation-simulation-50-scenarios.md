# 助手生成对话 50+ 场景离线模拟与参数拦截方案

## 1. 目标与结论

可以做到，而且项目里已经有可复用的基础：`backend/tests/assistant_harness.py`（离线对话回放）、`backend/tests/assistant_judge.py`（判定器）、`backend/tools/assistant_sim.py`（命令行入口）、`backend/tests/scenarios/assistant_scenarios.json`（现有 31 个场景）。

本方案在现有基础上扩展为：

- **脚本化离线驱动**：用 `ScriptedLlm` 回放剧本，不调用真实大模型，确定性、零费用。
- **至少 60 个场景**，其中**至少 50 次成功产出生成提案**（含“提案→用户改需求→重新出提案”的多轮场景）。
- **点击「开始生成」只拦截、不下单**：不调用 `jobs.create` / `jobs.regenerate`，不写任务库、不触发云端或本地引擎、不产生任何网络提交。
- **逐项拦截并比对**：歌名、英文风格、歌词正文、时长、`audit` 自审报告；并做三类比对：
  1. 助手本轮回复中展示的歌词/歌名 ↔ 提案参数（复用 `_reply_consistency_issues`）；
  2. 提案参数 ↔ 模拟点击后校验出的 `CreateGenerationJobRequest`（生成）或 overrides + 版本号（重做）；
  3. 提案歌词 ↔ 场景期望（必须包含/禁止包含的歌词指纹，专门防《雪落空山》这类旧歌词替换回归）。
- **输出 JSON 报告 + 控制台汇总**，并纳入 `unittest` 持续回归。

## 2. 当前状态分析（已确认）

- 对话主链路：`AssistantService.prepare()` → `AssistantService.stream()` 产出 SSE 事件；生成工具 `generate_music` / `regenerate_song` 只产出 `state=confirmation_required` 的 `proposal`，位于 `backend/app/assistant_tools.py` 的 `_generate()`（L712-L751）与 `_regenerate()`（L1022-L1064）。
- 点击提交入口：`AssistantService.submit_generation_proposal()`（`backend/app/assistant_service.py` L436-L493），当前会调用 `jobs.create()` / `jobs.regenerate()` 登记 queued 任务。`jobs.create()` 本身不发起网络提交（提交发生在 worker `run_once`），但会写任务库，**不满足本次“只拦截不下单”的要求**。
- 现有模拟器 `AssistantHarness.run()`（`backend/tests/assistant_harness.py` L275-L338）默认在每轮结束后对第一份提案调用 `submit_generation_proposal()`，即当前会登记任务。
- 判定器 `evaluate()`（`backend/tests/assistant_judge.py`）目前只检查提交真实性、工具覆盖、任务数量、文本关键词，**没有拦截提案参数并比对歌词**。
- 场景库现有 31 个场景；`test_assistant_scenarios.py` 断言 P0 数量与“点击后登记真实任务”，需要同步调整。
- 生成前自审：`_audit_lyrics_payload()`（L451-L534）会读取来源歌曲最新 LRC；一致性守卫：`_assert_reply_consistency()`（L630-L641）；二者是歌词回归测试的关键断言点，提案里的 `audit` 字段可直接用于判定。
- 重做版本号：`job_service.next_version_title()`（`backend/app/job_service.py` L42）是纯函数，可在不登记任务的情况下计算期望歌名。
- 假云端客户端：`backend/tests/test_jobs.py` 的 `FakeClient`，不会发起真实网络。

## 3. 改造方案

### 3.1 `backend/tests/assistant_harness.py`

**新增数据结构字段**

- `TurnRecord` 增加：
  - `proposals: list[dict]`：本轮所有 `tool.complete.output.proposal` 原样拦截（含 `type/params/summary/audit`）。
  - `clicks: list[dict]`：模拟点击后拦截的记录，结构见下。
  - `tool_outputs: list[dict]`：每个工具调用的完整 `output`（便于判定 `audit`、错误信息）。
- `Transcript` 增加：
  - `click_mode: str`（`"intercept"` 或 `"register"`，默认 `"register"`，保持旧判定器测试兼容）。
  - `submit_calls: int`：`FakeClient.submit_calls` 快照（仅用于报告，不代表真实网络）。

**新增截获逻辑**

- `AssistantHarness.run(scenario, *, click_mode="intercept")`：默认改为拦截模式。
- 新增 `_intercept_click(proposal) -> dict`，只做校验、不登记：
  - `type == "generate"`：去掉 `lyrics_from_song`，强制 `duration_seconds=300.0`，用 `CreateGenerationJobRequest.model_validate()` 校验；记录 `{"type":"generate","ok":True,"request":{...}}`，失败记录 `ok=False, error=str(exc)`。
  - `type == "regenerate"`：取 `params["song"]`，用 `SongLibrary.get()` 与 `jobs.list()` 找到源任务；用 `next_version_title(source_title, 现有所有任务歌名)` 计算期望新歌名；抽取 `style/lyrics/duration_seconds` 作为 overrides（时长强制 300）；记录 `{"type":"regenerate","ok":True,"song_id":...,"expected_title":...,"overrides":{...}}`，失败记录 `ok=False, error=...`。
  - 注意：`_create_ready_song()` 预置歌曲时仍使用真实 `jobs.create()+run_once()`（FakeClient），这是测试夹具，不属于点击提交；拦截模式下点击本身绝不新增任务。
- 点击记录的触发条件沿用 `scenario.get("click_proposal", True)`；拦截模式下**不再调用** `submit_generation_proposal`。
- 兼容 `click_mode="register"`：保留原有调用路径，仅用于需要验证任务登记行为的少量测试。
- `Transcript.new_jobs` 在拦截模式下应为空（点击不登记）。

### 3.2 `backend/tests/assistant_judge.py`

**新增硬性判定（按 `transcript.click_mode` 选择数据源）**

- `click_count(turn)`：拦截模式取 `len(turn.clicks)`，登记模式取 `len(turn.new_job_ids)`；旧的 `max_jobs` / `max_jobs_per_turn` 语义保持，但消息改为“点击提交”。
- 新增期望字段（均可选，写在 `scenario["expect"]`）：
  - `min_proposals` / `max_proposals` / `require_click`
  - `proposal_checks: [ { turn, type, title, title_contains, style_contains, lyrics_include, lyrics_exclude, min_body_lines, duration_seconds, audit_source_song, lyrics_corrected, click_ok } ]`
  - `required_tool_errors: [关键词]` / `max_tool_errors`（默认不限制）
  - `forbid_job_registration: true`（拦截模式默认启用）
- 新增硬性违规码：
  - `missing_proposal` / `too_many_proposals`
  - `proposal_title_mismatch` / `proposal_style_mismatch` / `proposal_lyrics_missing` / `proposal_forbidden_lyrics` / `proposal_duration_mismatch` / `proposal_body_too_short`
  - `reply_proposal_mismatch`：对每个提案调用 `app.assistant_tools._reply_consistency_issues(proposal.params.lyrics, proposal.params.title, turn.assistant_text)`，非空即违规（重做提案用 `song` 原名或 `summary.title` 兜底）。
  - `audit_source_mismatch` / `audit_correction_unexpected` / `audit_correction_missing`
  - `click_without_proposal` / `click_payload_mismatch`（点击校验出的 request/overrides 与提案参数在 `title/style/lyrics/duration_seconds` 上不一致）
  - `unexpected_job_registration`：拦截模式下出现 `new_job_ids` 非空
  - `missing_tool_error` / `unexpected_tool_error`
- 指标增加：`proposals`、`clicks`、`audit_checked`、`lyrics_corrected`、`submit_calls`。

### 3.3 `backend/tests/scenarios/assistant_scenarios.json`

保留现有 31 个场景，补充到 **≥60 个**，并给所有生成类场景加 `proposal_checks`。新增场景分组（共 29 个）：

1. **歌词回归与来源自审（8）**
   - 预置《雪落空山》LRC，生成一首全新歌曲：期望提案不含雪落空山任何歌词行。
   - 用户说“这首歌的歌词对齐是【估算】状态”后要求生成：不得触发沿用旧歌词（`audit.checked=false`）。
   - 用户说“不要用上次的歌词，重新写”并直接生成：不得读旧 LRC。
   - `lyrics_from_song=雪落空山` 且传入歌词过旧：期望 `lyrics_corrected=true`，提案歌词等于 LRC 正文。
   - `lyrics_from_song` 且正文一致：`lyrics_corrected=false`。
   - `lyrics_from_song` 指向不存在歌曲：`tool.error`、无提案、无点击。
   - 回复展示新歌词、工具参数复制旧歌词：期望 `tool.error`（一致性检查拦截）、无提案、无点击。
   - 回复歌名与提案歌名不一致：期望 `tool.error`、无提案、无点击。
2. **意图矩阵（5）**：否定指令不出提案；疑问句不出提案；有确认上下文回“跑吧”出提案并点击；无确认上下文只回“好”只出提案不点击；`先出歌词` 同句带“生成吧”仍只出歌词不提案。
3. **重新生成（5）**：原版/《歌名 (2)》歧义要澄清；纯器乐重做；重做不存在歌曲报错；用另一首歌 LRC 重做；第三次重做期望 `《歌名 (3)》`。
4. **参数守卫（5）**：空 style 报错；纯器乐空歌词报错；纯器乐段落模板 + `cot=full` 通过；歌词超长报错；时长始终被改成 300。
5. **工具与上下文（6）**：同轮重复相同调用只产生一次点击；状态查询不出提案；播放声明带“以播放器为准”；歌词对齐重试；长历史 6 轮；长历史 12 轮。

为满足“≥50 次触发生成”，在上述场景中安排 **10 个两轮提案场景**（第一轮出提案 → 用户要求改歌词/风格 → 第二轮重新出提案），保证套件总提案数 ≥50；同时保留约 15 个不产生提案的安全性场景。

**场景剧本编写约定（避免被一致性守卫误拦）**

- 需要带歌词/歌名的工具调用放在独立的一轮 `rounds` 里，且该轮 `text` 为空；说明性文字放到工具执行后的下一轮。
- 若同一轮既有回复歌词又有工具调用，回复歌词必须与工具参数一致，否则会按设计触发 `tool.error`（这类场景仅用于回归测试）。
- 预置歌曲用 `setup.ready_songs[].lrc`；需要“旧歌词”时显式写入 LRC，需要“估算”时用 `【估算】` 前缀。
- 期望字段示例：

```json
"expect": {
  "min_proposals": 1,
  "max_jobs": 1,
  "proposal_checks": [
    {
      "turn": 0,
      "type": "generate",
      "title": "夜路",
      "style_contains": ["dream pop"],
      "lyrics_include": ["路灯陪着晚归的人"],
      "lyrics_exclude": ["雪落空山"],
      "min_body_lines": 2,
      "duration_seconds": 300,
      "audit_source_song": null,
      "lyrics_corrected": false,
      "click_ok": true
    }
  ],
  "forbid_job_registration": true
}
```

### 3.4 `backend/tests/test_assistant_scenarios.py`

- `REQUIRED_SCENARIO_IDS` 增补关键新场景 ID（歌词回归、`lyrics_from_song` 校正、点击拦截、参数守卫等）。
- 把 P0 数量断言从“等于”改为“≥”，新增：
  - `test_scenario_library_has_at_least_60_scenarios`
  - `test_suite_produces_at_least_50_generation_proposals`（汇总所有 `turn.proposals`）
  - `test_no_click_registers_backend_job`（全部场景 `new_job_ids` 为空）
  - `test_click_payloads_match_proposals`（每个点击记录与对应提案一致）
  - `test_reply_text_matches_proposal_params`（判定器已覆盖，另设汇总断言）
  - `test_stale_lyrics_never_leak`（所有提案歌词中不得出现非期望来源的《雪落空山》行）
- 原 `test_submission_scenarios_register_real_backend_jobs` 改为 `test_submission_scenarios_intercept_click_payloads`，断言 `clicks[0]["request"]["title"]` / `expected_title` / `duration_seconds == 300`，不再断言 `new_jobs`。

### 3.5 `backend/tools/assistant_sim.py`

- `run_offline()` 默认使用 `click_mode="intercept"`。
- `_scenario_report()` 的每个 turn 增加：
  - `proposals`: `[{type, title, style, lyrics, duration_seconds, audit}]`（歌词全文保留，便于人工比对；不含任何密钥）
  - `clicks`: 拦截记录
- 汇总 `summary` 增加 `proposals_total`、`clicks_total`、`lyrics_corrected_total`、`registered_jobs_total`（应为 0）。
- 控制台输出每个场景的提案歌名、歌词首行、`audit.checked/corrected`，以及失败明细。
- `--live` 行为不变（仍只跑 6 个 P0、最多 4 轮；RunningHub 始终为 `FakeClient`）；由于 harness 默认改成拦截，live 也不会登记任务，符合“不真实提交”。

### 3.6 `backend/tests/test_assistant_sim.py`

- 适配新增报告字段（`proposals/clicks`），保持现有“实时模式零任务、报告不含密钥”的断言。
- 保留 `prepare_live_scenarios` 的 6 场景限制断言。

## 4. 假设与决策

- **驱动方式**：脚本化离线（用户已确认）；不调用真实 LLM。
- **拦截边界**：只拦截、不下单（用户已确认）；点击不写任务库、不调用引擎、不发起网络。
- **预置歌曲**：通过 `FakeClient` 在临时目录生成，属于测试夹具，不是用户点击提交。
- **默认模式**：`AssistantHarness.run()` 默认 `click_mode="intercept"`；旧判定器手工构造的 `Transcript` 默认 `"register"`，保持其单元测试兼容。
- **不做**：不修改生产代码（`backend/app/**` 除复用现有纯函数外不改）、不新增真实接口、不改前端。
- **报告位置**：沿用 `data/eval-reports/assistant-*.json`；验证时可传 `--data-dir` 指向临时目录。

## 5. 验证步骤

1. 只跑助手相关测试：

```powershell
python -m unittest discover -s backend/tests -p "test_assistant*.py" -v
```

2. 跑完整后端测试：

```powershell
npm run test:backend
```

3. 跑离线模拟并生成报告（示例，报告写入临时目录）：

```powershell
$tmp = Join-Path $env:TEMP ("assistant-eval-" + [guid]::NewGuid().ToString("N"))
python backend/tools/assistant_sim.py --data-dir $tmp
```

验收标准：

- 场景数 ≥60；总提案数 ≥50；P0 硬性违规为 0；P1 通过率 ≥90%。
- 所有场景 `new_job_ids` 为空（点击不登记任务）、`registered_jobs_total=0`。
- 每个提案都存在 `proposal_checks` 比对通过记录；回复与提案参数一致。
- 《雪落空山》旧歌词回归场景：新歌提案中不出现其歌词；显式沿用场景仅在期望时出现且 `audit` 正确。
- 报告 JSON 中不包含任何 API Key。

## 6. 不在本次范围

- 不使用真实大模型跑 50+ 场景（如需真实性抽查，仍用现有 `--live` 的 6 场景限制）。
- 不修改助手提示词、生成引擎、前端界面。
- 不真实提交云端 RunningHub 或本地 YuE2 生成任务。
