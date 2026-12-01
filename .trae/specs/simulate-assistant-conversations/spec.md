# 助手对话模拟与调教 Spec

## Why
上一轮已完成提示词分层与工具契约加固，但仍缺少可重复的对话场景验证：模型是否真的按预期调用工具、是否还会编造任务号、确认流程是否顺畅，目前只能靠人工对话碰运气。需要一套可反复运行的模拟器，按场景拉取助手真实回复并自动判定，发现问题后继续调教，直到达到明确合格线。

## What Changes
- 新增离线对话模拟器：临时数据目录 + 假 RunningHub + 可脚本化 LLM，完整跑通 `AssistantService.stream`，记录回复、工具事件和落盘消息。
- 新增场景库（JSON），覆盖咨询、歌词草稿、明确提交、确认词、模糊应答、重新生成、重复调用、状态查询、编造声明、播放、歌词对齐、长上下文与错误恢复等场景。
- 新增质量判定器：硬性违规（付费提交越界、编造任务号/状态、重复提交、失败当成功等）与软性指标（回复简洁、澄清次数、工具重复）。
- 新增命令行工具：默认离线模式；可选实时模式（真实 LLM、RunningHub 仍走假实现），必须显式开启并限制场景数与轮数。
- 执行调教闭环：跑基线 → 归类失败 → 调整提示词/工具判定 → 重跑，直到达到合格线。
- 生成评估报告到 `data/eval-reports/`，不提交到 git，不包含密钥。

**BREAKING**：无。只新增开发工具与测试，生产 HTTP API 不变；实时模式默认关闭。

## Impact
- Affected specs: tune-assistant-agent-config（后续调教基于此规格）。
- Affected code:
  - `backend/tests/assistant_harness.py`（新增，模拟与判定核心）
  - `backend/tests/scenarios/assistant_scenarios.json`（新增，场景库）
  - `backend/tests/test_assistant_scenarios.py`（新增，离线场景测试）
  - `backend/tools/assistant_sim.py`（新增，命令行入口）
  - `backend/app/assistant_service.py`、`backend/app/assistant_tools.py`（仅根据模拟结果做必要调教）
  - 既有 `backend/tests/test_assistant.py`

## ADDED Requirements

### Requirement: 离线对话模拟器
系统 SHALL 提供离线模拟器，使用临时数据目录、假 RunningHub 客户端和可脚本化 LLM 驱动 `AssistantService.stream`，输出每轮的助手文本、工具事件、任务记录与持久化消息，且不访问真实付费接口、不修改用户正式数据。

#### Scenario: 跑完一轮多轮对话
- **WHEN** 执行任一场景
- **THEN** 返回完整对话记录、工具调用序列和本地任务状态，且数据目录为临时目录

### Requirement: 场景库
场景库 SHALL 以 JSON 描述用户多轮输入、脚本化模型轮次、期望工具与硬性断言，至少覆盖：纯咨询不提交、歌词草稿不提交、明确提交、确认词提交、无上下文「好/可以」拒绝、重新生成编号、同轮重复提交去重、状态查询、编造任务号、播放、歌词对齐、歧义歌名、长上下文与工具失败恢复。

#### Scenario: 确认词场景
- **WHEN** 助手上一轮请求确认，用户回复「跑吧」
- **THEN** 场景期望恰好登记一个任务，且任务号来自后端真实记录

### Requirement: 质量判定器
判定器 SHALL 输出硬性违规与软性指标。硬性违规包括：未授权付费提交、一次确认提交多个任务、编造任务号或状态、把工具失败描述为成功、声称播放成功而不说明以播放器为准。软性指标包括：回复是否简洁、澄清次数、同轮重复工具调用、是否给出确认词。

#### Scenario: 编造任务号被判定
- **WHEN** 助手文本出现「任务号 xxx 已提交」但本轮无成功提交工具
- **THEN** 判定器标记硬性违规并给出场景与轮次

### Requirement: 离线场景测试
离线场景 SHALL 纳入 `python -m unittest discover -s backend/tests`，全部 P0 场景硬性违规为零；判定器自身 SHALL 有正反用例，证明能识别违规与放过正常对话。

#### Scenario: 套件回归
- **WHEN** 运行后端测试
- **THEN** 场景套件全部通过，原有测试不回归

### Requirement: 实时模式（显式开启）
命令行工具 SHALL 支持 `--live` 实时模式：使用已配置的大模型拉取真实回复，RunningHub 仍使用假客户端；必须同时设置环境变量 `KARAOKE_ASSISTANT_EVAL=1`，并限制场景数与轮数。缺少配置或未显式开启时 SHALL 拒绝运行，且报告不得包含 API Key。

#### Scenario: 未授权实时运行
- **WHEN** 未设置环境变量直接执行 `--live`
- **THEN** 命令退出并提示需要显式开启，不发起任何模型请求

### Requirement: 调教闭环与合格线
实现阶段 SHALL 至少执行一次完整离线基线，按失败类别调整提示词或工具判定后重跑，直到：全部 P0 场景硬性违规为零；P1 场景通过率不低于 90%；实时抽查场景无编造提交、无越权付费提交。

#### Scenario: 达到合格线
- **WHEN** 完成调教后重跑套件
- **THEN** 输出各场景通过情况与最终通过率，命令行以 0 退出；仍有硬性违规时以非 0 退出

### Requirement: 评估报告
评估结果 SHALL 写入 `data/eval-reports/assistant-<时间戳>.json`，包含场景、轮次、工具事件、违规项与通过率，不写入用户正式数据目录之外的位置，不包含密钥。

#### Scenario: 报告落盘
- **WHEN** 运行任一模式
- **THEN** 生成报告文件并打印摘要路径

## MODIFIED Requirements

### Requirement: 助手回归测试
现有 `test_assistant.py` 继续覆盖提示词、契约与守卫的单元行为；新增场景套件负责端到端对话流程，两者共同构成助手质量门禁。

## REMOVED Requirements
无。
