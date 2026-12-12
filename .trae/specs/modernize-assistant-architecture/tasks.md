# Tasks

> 本阶段只产出模块级决策蓝图，不写业务代码。每个任务产出一段设计，不是功能实现。

- [ ] Task 1: 成熟产品对标与映射
  - [ ] SubTask 1.1: 对比通用助手（ChatGPT/Claude 类）：提示词分层、动态上下文、工具调用、记忆、人工确认
  - [ ] SubTask 1.2: 对比工具型助手（Copilot/Trae 类）：计划-执行、工具结果契约、审批门槛、回归评测
  - [ ] SubTask 1.3: 对比国内综合助手（豆包/Kimi/通义类）：意图路由、知识库、来源展示、无命中策略
  - [ ] SubTask 1.4: 输出“做法 → 本项目是否采用 → 落在哪个模块”的映射表
  - [ ] SubTask 1.5: 明确不照搬项：多智能体、云端用户画像、自动付费、4 篇文档上向量库

- [ ] Task 2: 上下文管理器设计（新增 `backend/app/assistant_context.py`）
  - [ ] SubTask 2.1: 定义 `ContextSection`、`ContextPlan` 字段与含义
  - [ ] SubTask 2.2: 定义 `estimate_tokens()` 口径：CJK 按 1 字 1 token、其他按 4 字符 1 token
  - [ ] SubTask 2.3: 定义 `detect_help_intent()` 关键词与排除规则
  - [ ] SubTask 2.4: 定义 `HELP_SUMMARY`（≤200 token）内容
  - [ ] SubTask 2.5: 定义压缩顺序：较早历史 → 完整帮助 → 知识；`system` 与当前 `user` 不可压缩
  - [ ] SubTask 2.6: 画出现有 `assistant_service.py` 961–1009 行如何替换为一次 `build_context()` 调用

- [ ] Task 3: LLM 请求层设计（`assistant_llm.py`）
  - [ ] SubTask 3.1: 定义 `max_tokens` 默认值与调用方覆盖方式
  - [ ] SubTask 3.2: 定义第三方 400/422 不兼容时的识别与降级逻辑
  - [ ] SubTask 3.3: 说明对 DeepSeek/RunningHub、GLM、其他 OpenAI 兼容接口的影响
  - [ ] SubTask 3.4: 明确 usage 统计与流式输出不变

- [ ] Task 4: 工具 schema 精简设计（`assistant_tool_schemas.py`）
  - [ ] SubTask 4.1: 逐项列出 10 个工具当前 token 与目标 token
  - [ ] SubTask 4.2: 标记哪些描述与系统提示重复，应删除
  - [ ] SubTask 4.3: 给出 `generate_music`、`regenerate_song` 的精简后字段清单
  - [ ] SubTask 4.4: 明确“不新增工具”的约束与例外审批方式

- [ ] Task 5: 知识服务设计（`assistant_knowledge.py`）
  - [ ] SubTask 5.1: 定义文档元数据：`id/title/source/version/updated_at/confidence/keywords/text`
  - [ ] SubTask 5.2: 定义 `retrieve()` 返回结构变化
  - [ ] SubTask 5.3: 定义 `NO_HIT_TEXT` 与无命中回答边界
  - [ ] SubTask 5.4: 定义命中率统计口径与混合检索启用阈值（10 篇）
  - [ ] SubTask 5.5: 标注 4 篇现有文档的来源与版本

- [ ] Task 6: 会话记忆设计（`conversation_store.py`、`main.py`、`ChatPanel.svelte`）
  - [ ] SubTask 6.1: 定义会话 JSON `memory` 结构与 6 个固定 key
  - [ ] SubTask 6.2: 定义最多 12 条、冲突覆盖、注入 ≤300 token 的规则
  - [ ] SubTask 6.3: 定义偏好提取规则：只从“以后/每次/不要/固定”等明确表达提取
  - [ ] SubTask 6.4: 定义 `GET/DELETE /api/assistant/conversations/{id}/memory` 接口
  - [ ] SubTask 6.5: 定义前端查看/清除入口与空态

- [ ] Task 7: 观测与评测设计（`usage_store.py`、`assistant_regression.py`）
  - [ ] SubTask 7.1: 定义 `context` 分项字段：system/tool/knowledge/jobs/history/user/total/truncated
  - [ ] SubTask 7.2: 定义 20 个黄金场景清单与每个场景的检查项
  - [ ] SubTask 7.3: 定义指标：工具准确率、虚假提交率、输入/输出 token、首字延迟、总耗时
  - [ ] SubTask 7.4: 定义回归命令与基线对比报告格式

- [ ] Task 8: 路线图与决策包
  - [ ] SubTask 8.1: 为阶段 A/B/C 列出模块、收益、风险、依赖
  - [ ] SubTask 8.2: 写清阶段门槛与暂停条件
  - [ ] SubTask 8.3: 输出一页决策摘要与 6 个关键决策点
  - [ ] SubTask 8.4: 明确不做的范围：不重写助手、不换模型、不多智能体、不新增工具

- [ ] Task 9: 评审与冻结
  - [ ] SubTask 9.1: 用户评审模块设计、阶段顺序与决策点
  - [ ] SubTask 9.2: 冻结蓝图；实施阶段另建 Spec
  - [ ] SubTask 9.3: 实施 Spec 必须引用本蓝图的模块接口与验收指标

# Task Dependencies
- Task 1 是 Task 8 的对标依据
- Task 2 是 Task 3–7 的前置
- Task 3 与 Task 4 可并行
- Task 5 与 Task 6 可并行，但都依赖 Task 2
- Task 7 依赖 Task 2–6 的字段定义
- Task 8 依赖 Task 1–7
- Task 9 依赖 Task 8
