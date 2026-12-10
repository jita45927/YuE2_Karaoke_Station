# 助手架构现代化改造决策蓝图 Spec（模块级）

## Why
当前助手的主要问题不是“能不能用”，而是固定成本高、动态能力弱：平均每次请求 11,426 token，其中系统提示 8,043、工具定义 2,172，固定部分占 89%；软件帮助每次全量注入，占 22.6%；知识只有 4 篇关键词文档；没有 `max_tokens`、会话偏好记忆和黄金评测。

上一版蓝图停留在“六层架构”的概念层，无法指导开发。本版把每一层落到**具体模块、文件、接口、数据结构和调用顺序**，供你判断是否按这个设计实施。本阶段仍只写设计，不写业务代码。

## What Changes
- 新增 `assistant_context.py`：上下文管理器，负责意图路由、分项 token 估算、预算压缩和 `ContextPlan` 输出。
- 修改 `assistant_service.py`：把当前 961–1009 行的“手工拼 messages”改为调用上下文管理器；保留现有提示词常量和业务循环。
- 修改 `assistant_llm.py`：请求增加 `max_tokens=1600`，遇到第三方 400/422 不支持时自动去掉并重试。
- 修改 `assistant_tool_schemas.py`：精简 10 个工具描述，删除与系统提示重复的行为规则，目标总 token ≤1,500。
- 修改 `assistant_knowledge.py`：知识文档增加 `id/source/version/updated_at/confidence`；检索结果带元数据；无命中返回明确文案。
- 修改 `conversation_store.py`：会话 JSON 增加 `memory` 字段，保存最多 12 条偏好事实；增加读取、更新、清除方法。
- 修改 `usage_store.py`：LLM 事件增加上下文分项 token 字段。
- 扩展 `backend/tools/assistant_regression.py`：支持 20 个黄金场景与指标输出。
- 前端仅在阶段 C 增加“查看/清除记忆”入口；阶段 A、B 不改主界面。

**BREAKING**：无。HTTP API 只新增记忆读写接口，现有接口不变。

## 一页结论

1. **先省钱**：阶段 A 只改上下文组装、LLM 请求和工具描述，不改变用户看到的交互。目标平均输入 11.4K → 9K，固定开销 89% → 80%。
2. **再补可信**：阶段 B 给知识加来源/版本/无命中策略，并建立 20 个黄金场景，防止帮助类幻觉和改坏。
3. **最后做记忆**：阶段 C 才做会话偏好记忆和可选混合检索；文档少于 10 篇时不引入向量库。
4. **不重写**：保留现有提示词章节、10 个工具、生成链路、付费确认和 392 项回归测试。
5. **需要你拍板**：是否按 A→B→C、`max_tokens` 是否接受 1600、记忆是否默认关闭、混合检索是否以 10 篇为门槛。

## 成熟产品做法与本项目映射

| 能力 | 通用助手（ChatGPT/Claude 类） | 工具型助手（Copilot/Trae 类） | 国内综合助手（豆包/Kimi/通义类） | 本项目采用 | 落在哪个模块 |
|---|---|---|---|---|---|
| 提示词分层 | 系统/开发者/工具/上下文分层 | 计划、执行、验证分阶段 | 角色、技能、知识分区 | 保留现有 13 段常量，新增动态上下文层 | `assistant_service.py` + `assistant_context.py` |
| 动态上下文 | 按意图检索、压缩历史 | 按仓库/文件相关性取上下文 | 按意图路由知识库 | 帮助按需注入、分项 token 预算、历史压缩 | `assistant_context.py` |
| 工具调用 | function calling + 结果契约 | 工具审批、失败重试、去重 | 技能路由 + 参数校验 | 保留 10 工具，精简 schema，沿用去重/重试/确认 | `assistant_tool_schemas.py` + 现有 `execute_tool` |
| 知识检索 | 检索增强 + 引用 | 代码索引 + 片段引用 | 知识库 + 来源展示 | 4 篇文档加来源/版本；命中才引用，无命中如实说 | `assistant_knowledge.py` |
| 记忆 | 会话记忆 + 用户可管理 | 工作区上下文，不跨项目 | 偏好记忆 + 清除入口 | 滚动摘要保留；阶段 C 增加 12 条会话偏好 | `conversation_store.py` |
| 人工确认 | 高风险操作确认 | 命令/修改审批 | 付费/敏感操作确认 | 沿用“开始生成”按钮与提交边界 | 现有前端 + 后端 |
| 评测观测 | 场景评测、成本指标 | 回归集、工具准确率 | 人工反馈 + badcase | 20 个黄金场景 + 分项 token + 虚假提交率 | `assistant_regression.py` + `usage_store.py` |
| 安全护栏 | 注入防护、真实性约束 | 权限边界、沙箱 | 内容安全、权限控制 | 现有真实性守卫 + 注入提示 + 密钥脱敏 | `assistant_service.py` |

**不照搬的做法：** 多智能体编排、云端长期用户画像、自动执行付费操作、为 4 篇文档引入向量数据库。这些在当前规模下收益低、风险高。

## 按提交顺序的改造清单

| 顺序 | 阶段 | 文件 | 改什么 | 验证 |
|---|---|---|---|---|
| 1 | A | 新增 `assistant_context.py` | token 估算、帮助意图、`ContextPlan`、压缩顺序 | 单元测试覆盖 3 类意图与超预算 |
| 2 | A | `assistant_service.py` | 用 `build_context()` 替换手工拼 messages | 现有助手测试不回归 |
| 3 | A | `assistant_llm.py` | `max_tokens=1600` 与不兼容降级 | 模拟 400/422 测试 |
| 4 | A | `assistant_tool_schemas.py` | 10 个工具描述精简到 ≤1,500 token | schema token 测试 + 工具调用回归 |
| 5 | A | `usage_store.py` | 记录 system/tool/knowledge/history 分项 | 事件字段断言 |
| 6 | B | `assistant_knowledge.py` | 来源、版本、置信度、无命中文案 | 有/无命中测试 |
| 7 | B | `assistant_regression.py` | 20 个黄金场景与指标 | 回归命令可重复 |
| 8 | C | `conversation_store.py` + `main.py` | 会话 memory 与读写接口 | 记忆延续/冲突/清除测试 |
| 9 | C | `ChatPanel.svelte` | 查看/清除记忆入口 | `npm run check` |

## Impact
- 受影响能力：助手对话、软件帮助、知识检索、评测、用量统计。
- 受影响文件：
  - 新增 `backend/app/assistant_context.py`
  - `backend/app/assistant_service.py`
  - `backend/app/assistant_llm.py`
  - `backend/app/assistant_tool_schemas.py`
  - `backend/app/assistant_knowledge.py`
  - `backend/app/conversation_store.py`
  - `backend/app/usage_store.py`
  - `backend/app/main.py`（仅记忆接口）
  - `backend/tools/assistant_regression.py`
  - `frontend/src/lib/ChatPanel.svelte`（阶段 C）
- 不改变：生成任务队列、YuE2 本地引擎、RunningHub 调用、付费确认流程。

## 现状与目标差距（模块级）

| 模块 | 当前实现 | 具体问题 | 目标实现 |
|---|---|---|---|
| 上下文组装 | `assistant_service.py` 961–1009 行顺序 append | 帮助必注入、无分项预算、难以测试 | `assistant_context.build_context()` 返回 `ContextPlan` |
| 提示词 | `API_ONLY_PROMPT` 13 段常量，11,889 字符 | 固定 8,043 token，无动态裁剪 | 保留常量，新增动态帮助/知识/记忆层 |
| 工具定义 | `assistant_tool_schemas.py` 10 个工具，5,032 字符 | 描述与系统提示重复，2,172 token | 目标 ≤3,500 字符，≤1,500 token |
| LLM 请求 | `assistant_llm.py` 固定 temperature 0.7 | 无 `max_tokens`，输出无硬上限 | 增加 1600 上限与不兼容降级 |
| 知识检索 | `assistant_knowledge.py` 4 篇文档、关键词 top2 | 无来源/版本/置信度，无命中无策略 | 增加元数据、`NO_HIT_TEXT`、命中率统计 |
| 历史预算 | `_budgeted_history()` 24,000 字符 | 字符口径中英文不均 | 改为 token 预算 6,000，保留摘要 |
| 记忆 | 只有滚动摘要 | 不保存稳定偏好，用户无法查看/清除 | 会话 JSON `memory`，最多 12 条，可清除 |
| 观测 | `usage_store` 记录总 token | 不知道钱花在哪一段 | 记录 system/tools/knowledge/history/user 分项 |
| 评测 | `assistant_regression.py` + 392 单测 | 缺少真实对话质量与成本趋势 | 20 个黄金场景 + 8 项指标 |

## 目标数据流

```text
用户消息
  ↓
AssistantService.prepare()
  ↓
assistant_context.build_context()
  ├─ 意图路由：help / generation / lyrics / playback / query / chat
  ├─ 读取：固定提示、帮助摘要或完整帮助、知识命中、最近任务、历史、记忆
  ├─ 分项估算 token，按预算顺序压缩
  └─ 输出 ContextPlan(messages, sections, total_tokens, truncated)
  ↓
OpenAICompatibleClient.stream(max_tokens=1600)
  ↓
工具运行时（现有 execute_tool + 去重 + 重试 + 付费确认）
  ↓
保存回复、工具记录、记忆事实
  ↓
usage_store 记录分项 token 与延迟
```

## ADDED Requirements

### Requirement: 上下文管理器模块
新增 `backend/app/assistant_context.py`，对外提供：

```python
@dataclass
class ContextSection:
    name: Literal["system", "help", "knowledge", "jobs", "history", "memory", "user"]
    text: str
    tokens: int
    required: bool

@dataclass
class ContextPlan:
    messages: list[dict]
    sections: list[ContextSection]
    total_tokens: int
    truncated: list[str]

def estimate_tokens(text: str) -> int: ...
def detect_help_intent(user_text: str) -> bool: ...
def build_context(prepared, *, help_text: str, knowledge: str, jobs_context: str,
                  history: list[dict], memory: str) -> ContextPlan: ...
```

职责：
1. 固定提示、工具 schema 由调用方传入，不在此模块复制。
2. 帮助意图命中时注入完整 `APP_HELP`；否则注入 `HELP_SUMMARY`（≤200 token）。
3. 按“较早历史 → 完整帮助 → 知识”的顺序压缩；`system` 与当前 `user` 永远 `required=True`。
4. 输出分项 token，供 usage 记录与评测使用。

#### Scenario: 生成请求
- **WHEN** 用户说“生成一首中文女声摇滚，300 秒”
- **THEN** `sections` 中 `help` 只有摘要，`knowledge` 可为空，`total_tokens` 比当前下降

#### Scenario: 帮助请求
- **WHEN** 用户问“DeepSeek API 在哪里设置”
- **THEN** `sections` 中 `help` 为完整帮助，回答可引用真实菜单路径

#### Scenario: 超预算
- **WHEN** 历史 + 帮助 + 知识超过预算
- **THEN** 先压缩历史，再降级帮助为摘要；`truncated` 记录被压缩项，`user` 不变

### Requirement: 帮助意图路由
`detect_help_intent()` SHALL 覆盖以下模式：`怎么/如何/在哪/哪里/设置/配置/报错/失败/日志/支持/限制/收费/API/模型/对齐/更新`。纯生成、改词、播放、查询任务不得命中。帮助摘要 `HELP_SUMMARY` SHALL 不超过 200 token，只说明助手能做什么、不能做什么。

#### Scenario: 防止误判
- **WHEN** 用户说“生成失败的那首歌再生成一次”
- **THEN** 这是生成/查询意图，不注入完整帮助

#### Scenario: 帮助覆盖
- **WHEN** 用户问“本地生成失败日志在哪”
- **THEN** 命中帮助意图，注入完整帮助中的日志路径

### Requirement: LLM 请求硬上限
`OpenAICompatibleClient.stream()` SHALL 在 payload 中增加 `max_tokens`（默认 1600，可由调用方覆盖）。若服务商返回 400/422 且错误信息包含 `max_tokens`，SHALL 去掉该字段并重试一次；其他错误不得吞掉。

#### Scenario: 正常支持
- **WHEN** 服务商接受 `max_tokens`
- **THEN** 输出在 1600 token 处停止，usage 正常记录

#### Scenario: 不兼容降级
- **WHEN** 服务商拒绝 `max_tokens`
- **THEN** 自动重试一次且不报错，日志记录降级

### Requirement: 工具 schema 精简
`assistant_tool_schemas.py` 中每个工具 SHALL 只保留：名称、一句用途、参数 JSON Schema、必填项、枚举值。以下内容 SHALL 移到系统提示，不得重复：生成状态机、确认语义、真实性规则、歌词复用规则、失败处理流程。

目标：
- `generate_music` ≤450 token
- `regenerate_song` ≤350 token
- 其余单工具 ≤150 token
- 总工具定义 ≤1,500 token

#### Scenario: 参数仍完整
- **WHEN** 模型收到压缩后的 `generate_music`
- **THEN** 仍能填写 title/style/lyrics/duration/cot/steps/cfg/seed

### Requirement: 知识服务元数据
`assistant_knowledge.py` 的每篇文档 SHALL 增加：

```python
{
  "id": "style-tags",
  "title": "英文风格标签",
  "source": "internal://assistant-knowledge/style-tags",
  "version": 1,
  "updated_at": "2026-12-10",
  "confidence": "high",
  "keywords": (...),
  "text": "..."
}
```

`retrieve()` 返回完整元数据；`format_for_prompt()` 在每篇前标注 `【来源：...｜版本：...｜更新：...】`。无命中时返回 `NO_HIT_TEXT`，助手不得编造界面、按钮、价格或参数。

#### Scenario: 有命中
- **WHEN** 用户问歌词时长预算
- **THEN** 回答带内部来源与版本，不额外编造规则

#### Scenario: 无命中
- **WHEN** 用户问帮助文档未覆盖的价格
- **THEN** 回答“当前资料没有这项信息”，不虚构价格

### Requirement: 会话偏好记忆
`conversation_store.py` 的会话 JSON 增加：

```json
"memory": {
  "updated_at": "2026-12-10T...",
  "facts": [
    {"key": "language", "value": "中文", "updated_at": "..."},
    {"key": "vocal_gender", "value": "女声", "updated_at": "..."}
  ]
}
```

规则：
- 最多 12 条；`key` 固定枚举：`language / genre / vocal_gender / energy / duration / avoid`。
- 同一 `key` 新值与旧值冲突时覆盖，不追加。
- 只从用户明确表达中提取，例如“以后都用中文女声”“不要电音”“固定 300 秒”。
- 注入为紧凑块，≤300 token。
- 提供 `get_memory(conversation_id)`、`clear_memory(conversation_id)`；清除只删记忆，不删对话。

#### Scenario: 偏好延续
- **WHEN** 用户先说“以后都做中文女声”，下一首只说“再来一首”
- **THEN** 提案沿用中文女声，并允许本轮覆盖

#### Scenario: 冲突更新
- **WHEN** 用户改说“这次要男声”
- **THEN** `vocal_gender` 更新为男声，不保留两条矛盾记录

### Requirement: 分项用量观测
`usage_store.record_llm_call()` SHALL 接收可选 `context` 字段：

```json
{
  "system_tokens": 8043,
  "tool_tokens": 2172,
  "knowledge_tokens": 151,
  "jobs_tokens": 420,
  "history_tokens": 600,
  "user_tokens": 35,
  "total_tokens": 11421,
  "truncated": ["history"]
}
```

用于回答“钱花在哪一段”，并支持按阶段对比。

### Requirement: 黄金对话评测
`backend/tools/assistant_regression.py` SHALL 支持外部场景文件 `backend/tools/golden_conversations.json`，至少 20 个场景，覆盖：生成、改词、拒绝、帮助、失败排查、提示词注入、记忆、上下文压缩、确认词、重复提交。

每个场景记录：
- 工具调用序列是否正确
- 是否出现虚假提交声明
- 输入/输出 token
- 首字延迟与总耗时
- 通过/失败与失败原因

#### Scenario: 虚假提交
- **WHEN** 模型未调用生成工具却声称“已提交”
- **THEN** 场景失败并输出原文

#### Scenario: 成本回归
- **WHEN** 改造后重跑同一场景
- **THEN** 平均输入 token 不高于基线 90%，否则告警

## 三阶段路线与模块对应

### 阶段 A：成本优先（推荐先做）
涉及模块：`assistant_context.py`、`assistant_llm.py`、`assistant_tool_schemas.py`、`usage_store.py`。
- 帮助按需注入
- `max_tokens=1600`
- 工具 schema 精简
- 分项 token 记录
门槛：平均输入 ≤9K、固定开销 ≤80%、黄金场景质量不低于基线。

### 阶段 B：可信优先
涉及模块：`assistant_knowledge.py`、`assistant_regression.py`。
- 知识来源/版本/置信度
- 无命中策略
- 20 个黄金场景与指标
门槛：帮助类幻觉为 0、无命中 100% 如实说明。

### 阶段 C：体验优先（可选）
涉及模块：`conversation_store.py`、`main.py`、`ChatPanel.svelte`。
- 会话偏好记忆
- 记忆查看/清除
- 文档超过 10 篇时再评估混合检索
门槛：真实对话出现重复偏好，或知识文档超过 10 篇。

## 关键决策点

| 决策 | 推荐 | 不选的后果 |
|---|---|---|
| 是否按 A → B → C | 是 | 一次性做记忆/向量库，周期长、收益不确定 |
| `max_tokens` 默认值 | 1600 | 保持无上限，偶发超长输出 |
| 工具 schema 是否压缩 | 是 | 每次多付约 700–900 token |
| 记忆默认是否开启 | 阶段 C 再开 | 提前引入隐私与误记忆问题 |
| 混合检索阈值 | 10 篇文档 | 过早引入向量库和额外延迟 |
| 评测频率 | 每次发布必跑 | 改坏了才发现 |

## 验收指标

| 指标 | 基线 | 阶段 A | 阶段 B |
|---|---:|---:|---:|
| 平均输入 token | 11,426 | ≤9,000 | 保持 |
| 最大输入 token | 14,893 | ≤12,000 | 保持 |
| 固定开销占比 | 89% | ≤80% | 保持 |
| 工具定义 token | 2,172 | ≤1,500 | 保持 |
| 帮助类幻觉 | 未测 | 未测 | 0 |
| 虚假提交声明 | 0 | 0 | 0 |
| 黄金场景数 | 0 | 0 | ≥20 |
| 后端回归 | 392 通过 | 不回归 | 不回归 |

## MODIFIED Requirements
- 现有 `_budgeted_history()` 从字符预算改为 token 预算，保留摘要行为。
- 现有 `OpenAICompatibleClient` 保持温度、流式、usage、DeepSeek 思考关闭，仅新增输出上限与降级。
- 现有 10 个工具数量不变；新增接口只用于记忆读取/清除。

## REMOVED Requirements
无。
