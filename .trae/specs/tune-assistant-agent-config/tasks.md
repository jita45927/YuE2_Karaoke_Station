# Tasks

- [x] Task 1: 提示词分层重构（assistant_service.py）
  - [x] SubTask 1.1: 按「角色与目标 / 能力边界 / 工具契约 / 生成状态机 / 真实性与失败处理 / 对话风格 / 每轮自检」拆分为常量并拼接，领域生成规则原文保留
  - [x] SubTask 1.2: 更新确认语义，与 has_explicit_generation_intent 的显式指令、确认上下文一致，删除「好/可以一律不算确认」的矛盾表述
  - [x] SubTask 1.3: 加入每轮自检清单（是否调用了工具、是否在无工具时声称提交、是否复述真实状态）

- [x] Task 2: 工具契约与循环保护（assistant_tools.py、assistant_service.py）
  - [x] SubTask 2.1: 统一工具结果字段（ok/summary/state/retryable/hint/confirm_words），权限拒绝返回结构化确认指引
  - [x] SubTask 2.2: 同轮相同工具+相同参数调用复用首次结果并标注 deduplicated
  - [x] SubTask 2.3: 限制单轮工具调用总数与轮数；失败后禁止原样立即重试，向模型返回下一步提示

- [x] Task 3: 真实性守卫（assistant_service.py）
  - [x] SubTask 3.1: 检测本轮回复中的提交类声明与成功提交工具记录
  - [x] SubTask 3.2: 违规时追加更正说明，并按更正后的文本落盘
  - [x] SubTask 3.3: 用户询问历史记录时豁免，避免误伤

- [x] Task 4: 上下文预算与任务状态注入（assistant_service.py）
  - [x] SubTask 4.1: 按字符预算构建历史，超出时截断较早消息
  - [x] SubTask 4.2: 将较早轮次压缩为确定性摘要（用户意图、结论、工具结果）
  - [x] SubTask 4.3: 注入最近任务列表（标题、ID、状态）作为真实状态上下文

- [x] Task 5: 前端工具状态展示（ChatPanel.svelte）
  - [x] SubTask 5.1: 区分待确认、执行中、成功、失败、可重试状态，失败不得显示为成功
  - [x] SubTask 5.2: 提交成功时展示真实任务 ID 与状态；待确认时展示确认词

- [x] Task 6: 回归测试
  - [x] SubTask 6.1: 后端用例：确认词提交一次、无上下文拒绝、同轮重复调用去重、编造任务号被更正、历史预算保留任务状态
  - [x] SubTask 6.2: 前端用例：待确认与失败状态渲染；运行 svelte-check 与前端测试

# Task Dependencies
- Task 3 依赖 Task 1
- Task 5 依赖 Task 2
- Task 6 依赖 Task 1、Task 2、Task 3、Task 4、Task 5
