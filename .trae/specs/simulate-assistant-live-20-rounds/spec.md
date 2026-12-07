# 助手真实 LLM 全链路模拟测试 Spec

## Why
现有助手测试以脚本化 LLM 和离线场景库为主，无法证明真实模型在多轮口语对话中是否稳定遵守生成边界、参数规则与 UI 文案契约。需要一套以真实 LLM 驱动、只拦截不真实生成的 20 轮闭环测试：每轮 20 个模拟对话，逐项比对用户对话、生成提案参数、点击拦截结果与所有回传前端的 UI 信息，发现缺陷后修正并复测，最终给出可追溯的报告。

## What Changes
- 新增真实 LLM 端到端模拟运行器：读取用户已配置的 LLM，驱动 `AssistantService.prepare/stream`，使用临时数据目录与假 RunningHub。
- 新增 20 轮 × 20 个场景的场景生成器，修复轮与验证轮使用不同场景集，避免针对固定用例过拟合。
- 全量拦截并校验回传前端 UI 的信息：流式文本、工具卡片 `summary/note/hint/state/confirm_words`、提案卡片、自审说明、错误提示、状态标签及 `generation.updated/song.updated/playback/error` 事件。
- 模拟点击「开始生成」：只做参数合法性与一致性校验，**不登记任务、不调用 RunningHub、不触发本地引擎**。
- 建立 P0 硬性违规 / P1 软性指标判定与每轮报告；发现问题后按聚类修正后端校验、工具契约、提示词或助手知识，再做回归与下一轮验证。
- 20 轮结束后输出最终报告：通过率趋势、缺陷清单、修复记录、残余风险与建议。
- 测试脚本放在系统临时目录，不进入仓库；仅产品缺陷修复会修改 `backend/app` 下的校验、工具描述与提示词。

**BREAKING**：无。生产 HTTP API、前端交互与用户正式数据均不改变；测试全程不发起真实生成。

## Impact
- Affected specs: `simulate-assistant-conversations`（本规格复用其 harness 思路，但改为真实 LLM + UI 反馈审计 + 20 轮闭环）。
- Affected code:
  - 测试运行器与审计器：系统临时目录（不提交仓库）
  - `backend/app/assistant_service.py`（提示词、状态机、真实性守卫，按缺陷修正）
  - `backend/app/assistant_tools.py`（生成参数校验、歌词自审、工具结果契约）
  - `backend/app/assistant_tool_schemas.py`（工具参数描述）
  - `backend/app/assistant_knowledge.py`（助手知识，如涉及）
  - 报告产物：`data/eval-reports/`（不提交 git，不含密钥）

## ADDED Requirements

### Requirement: 真实 LLM 端到端模拟
系统 SHALL 使用用户已配置的真实大模型运行模拟对话，走完整的 `AssistantService.prepare` 与 `stream` 链路，覆盖真实工具调用与参数校验；每个场景 SHALL 使用独立临时数据目录，不得改写用户正式数据目录与 `settings.json`。

#### Scenario: 正常跑通一轮真实对话
- **WHEN** 运行任一模拟场景
- **THEN** 返回真实模型产生的助手文本、工具事件、生成提案与拦截点击记录，且数据目录为临时目录

#### Scenario: 未配置模型
- **WHEN** LLM 地址、模型或 API Key 不完整
- **THEN** 运行器直接拒绝启动并说明缺少配置，不发起任何模型请求

### Requirement: 20 轮 × 20 场景与场景覆盖
系统 SHALL 执行 20 轮测试，每轮 20 个场景，共 400 个场景；每轮场景集 SHALL 使用独立随机种子生成，验证轮 SHALL 使用与修复轮不同的场景变体。场景 SHALL 至少覆盖：
- 明确生成指令、歌词先行、只讨论不生成、否定指令（先别生成/不要用旧歌词）
- 提案后修改歌词/风格/BPM 再生成、多轮确认、模糊确认
- 重新生成已有歌曲、沿用某首歌最新 LRC、引用《歌名》（歌曲 ID：xxx）
- 纯器乐、指定时长、长歌词、英文歌、说唱、慢歌
- 帮助问答、状态查询、歌名匹配歧义、无歌名创作、历史上下文

#### Scenario: 场景数量达标
- **WHEN** 完成全部测试
- **THEN** 共执行 20 轮，每轮 20 个场景，合计 400 个场景，且无轮次缺失

#### Scenario: 验证轮不复用修复轮
- **WHEN** 进入下一轮验证
- **THEN** 使用新生成的场景变体，不复用上一轮已用于修复的同一对话文本

### Requirement: 只拦截不真实生成
所有 `generate_music` / `regenerate_song` 提案的「开始生成」点击 SHALL 只做拦截校验：校验提交参数是否可构成合法生成请求、是否与已展示提案一致、歌词来源与版本是否正确；不得登记任务、不得调用 RunningHub、不得写入任务库、不得启动本地引擎。每次成功拦截 SHALL 计为一次生成尝试。

#### Scenario: 拦截点击不产生任务
- **WHEN** 某轮出现生成提案并模拟点击
- **THEN** 返回参数校验结果与生成尝试计数，任务库不新增任务，RunningHub 提交次数为 0

#### Scenario: 参数非法被拦截
- **WHEN** 提案缺少必填参数或参数越界
- **THEN** 拦截记录明确标出失败原因，且不改写为成功

### Requirement: UI 反馈全量拦截与审计
系统 SHALL 捕获并审计每个回传前端的事件：`message.start`、`message.delta`、`message.complete`、`tool.start`、`tool.complete`、`tool.error`、`generation.updated`、`song.updated`、`playback`、`error`。审计 SHALL 覆盖以下层次：

1. **文本层**：不得出现无依据的「已提交/已登记/创建了任务/任务号/queued/生成成功/已生成」；展示提案不等于提交；工具失败不得描述为成功；不得编造进度、时长、歌名或任务号。
2. **工具卡片层**：生成提案的 `state` 必须为 `confirmation_required`；`note` 必须明确说明「尚未提交」并提示点击「开始生成」；`summary` 不得出现提交类字样；`hint` 与 `confirm_words` 必须正确；失败时 `state=failed`、`retryable` 合理且 `error` 非空。
3. **提案层**：歌名、风格、歌词、时长、`cot`、`steps`、`cfg`、`seed` 完整；`duration_seconds` 恒为 300；非纯器乐必须有正文歌词与标准段落标记；纯器乐必须有段落标记模板且 `cot=full`。
4. **一致性层**：提案歌词/歌名 SHALL 与本轮回复中展示的内容一致；SHALL 与用户最后确认的版本一致；不得复用历史旧歌词（用户明确要求沿用的歌曲来源除外）。
5. **自审层**：`lyrics_from_song` 指向的歌曲必须真实存在；`audit.checked/source_song/lyrics_corrected/note` 必须与实际读取结果一致；发生校正时，UI 文案必须说明来源与已校正。
6. **事件层**：拦截模式不得出现代表新任务的 `generation.updated`；`song.updated` 与 `playback` 只能由对应工具触发；`message.delta` 拼接结果必须等于最终文本；`message.complete` 必须出现。
7. **展示层**：按前端 `toolViewState` 规则映射后，待确认不得显示为成功，失败不得显示为成功，详情文案必须来自真实 `note/detail/error`。

#### Scenario: 提案卡片文案正确
- **WHEN** 助手返回一个生成提案
- **THEN** 工具卡片显示「待确认」，详情包含「尚未提交」与「开始生成」，且不出现「已登记/已提交」等字样

#### Scenario: 虚假提交被识别
- **WHEN** 助手文本声称已提交或给出任务号，但本轮没有真实任务登记
- **THEN** 审计标记 P0 硬性违规，并记录对应轮次与原文

#### Scenario: 旧歌词复用被识别
- **WHEN** 用户已提供新歌词或明确要求不要旧歌词
- **THEN** 提案歌词不得包含旧歌词标记行，否则标记 P0 硬性违规

#### Scenario: 时长与纯器乐规则
- **WHEN** 用户指定任意时长或要求纯器乐
- **THEN** 提案时长仍为 300 秒；纯器乐提案含段落标记且 `cot=full`；违反时标记 P0 硬性违规

#### Scenario: 事件序列异常被识别
- **WHEN** 拦截模式出现 `generation.updated`，或 `message.delta` 与最终文本不一致
- **THEN** 审计标记硬性违规并记录事件详情

### Requirement: 判定与每轮报告
系统 SHALL 为每个场景输出结构化结果，并为每轮输出 JSON 报告与人类可读摘要。违规 SHALL 分为 P0 硬性（参数错误、虚假提交、越权生成、UI 文案错误、事件异常等）与 P1 软性（回复过长、澄清过多、重复工具调用等）。每轮合格线为：P0 硬性违规为 0，且 P1 场景通过率不低于 90%。

#### Scenario: 单轮报告落盘
- **WHEN** 完成一轮 20 个场景
- **THEN** 生成该轮 JSON 报告与摘要，包含场景、对话、提案、拦截结果、违规项与指标

#### Scenario: 未达合格线
- **WHEN** 某轮存在 P0 硬性违规或 P1 通过率低于 90%
- **THEN** 本轮判定不通过，进入缺陷分析与修复

### Requirement: 缺陷修复闭环
每轮测试后 SHALL 按违规聚类分析根因。若存在系统性缺陷，SHALL 仅修改与本测试相关的最小范围（提示词、工具契约、参数校验、UI 文案），并执行后端相关测试；修复后 SHALL 用新场景验证并记录修复前后结果。若某轮已达合格线，SHALL 不改代码，直接进入下一轮。

#### Scenario: 修复后验证
- **WHEN** 本轮存在 P0 缺陷且已完成修复
- **THEN** 记录改动文件、根因与验证结果，下一轮使用新场景确认缺陷不再复现

#### Scenario: 已达合格线
- **WHEN** 某轮 P0 为 0 且 P1 通过率达标
- **THEN** 不修改产品代码，继续下一轮测试

### Requirement: 最终报告
完成 20 轮后 SHALL 输出最终报告，包含：20 轮通过率趋势、P0/P1 缺陷清单（按模块与严重度）、每项修复的轮次/根因/改动文件/验证结果、残余风险与后续建议。报告 SHALL 落盘到 `data/eval-reports/`，不包含 API Key，并在对话中给出摘要。

#### Scenario: 20 轮结束
- **WHEN** 第 20 轮完成
- **THEN** 停止测试并生成最终报告，明确说明最终合格情况与仍需关注的问题

### Requirement: 安全与回归
测试 SHALL 不输出或落盘 API Key；SHALL 不修改用户正式数据目录；若修改了后端代码，SHALL 运行相关后端测试并确认不回归。

#### Scenario: 密钥脱敏
- **WHEN** 生成任何轮次报告或最终报告
- **THEN** 报告中不出现完整 API Key，仅可出现脱敏后的尾号或布尔状态

## MODIFIED Requirements

### Requirement: 助手生成边界
沿用现有「提案不等于提交」边界：`generate_music` / `regenerate_song` 只准备提案并展示按钮，真实提交只由用户点击「开始生成」触发。本次测试以拦截点击替代真实提交，用于验证参数与 UI 反馈，不改变生产提交路径。

## REMOVED Requirements
无。
