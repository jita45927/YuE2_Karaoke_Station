# Tasks

- [x] Task 1: 搭建真实 LLM 模拟运行器（系统临时目录，不入库）
  - [x] SubTask 1.1: 读取 `data/settings.json` 的 LLM 配置（脱敏展示），装配临时数据目录、假 RunningHub、SettingsStore、JobService、SongLibrary、AssistantService 与真实 OpenAI 兼容客户端
  - [x] SubTask 1.2: 实现场景生成器，每轮生成 20 个场景，覆盖明确生成、歌词先行、只讨论、否定指令、提案后修改、重新生成、沿用 LRC、引用歌曲 ID、纯器乐、指定时长、长歌词、英文/说唱/慢歌、帮助问答、状态查询、歧义歌名、无歌名创作、历史上下文
  - [x] SubTask 1.3: 实现「开始生成」拦截点击：仅校验生成参数与提案一致性，不登记任务、不调用 RunningHub、不启动本地引擎，并统计生成尝试次数

- [x] Task 2: 实现 UI 反馈全量审计器
  - [x] SubTask 2.1: 捕获 `message.start/delta/complete`、`tool.start/complete/error`、`generation.updated`、`song.updated`、`playback`、`error` 全部事件
  - [x] SubTask 2.2: 实现文本层、工具卡片层、提案层、一致性层、自审层、事件层六类审计规则
  - [x] SubTask 2.3: 按前端 `toolViewState` 规则复算 tone/label/detail/hint/hasProposal，校验待确认与失败不会被展示为成功

- [x] Task 3: 实现判定与每轮报告
  - [x] SubTask 3.1: 定义 P0 硬性违规与 P1 软性指标，落实每轮合格线（P0=0，P1 通过率 ≥90%）
  - [x] SubTask 3.2: 输出每轮 JSON 明细与 Markdown 摘要，含对话原文、提案参数、拦截结果、违规项、指标与修复建议

- [x] Task 4: 第 1 轮基线测试（20 个真实对话场景）
  - [x] SubTask 4.1: 运行第 1 轮并确认 20 个场景全部产出对话、提案/工具事件与拦截记录
  - [x] SubTask 4.2: 按违规聚类分析根因，区分系统缺陷、提示词缺陷、场景预期问题、模型偶发问题

- [x] Task 5: 第 1 轮缺陷修复与回归（如存在缺陷）
  - [x] SubTask 5.1: 仅修改与测试相关的最小范围（提示词、工具契约、参数校验、UI 文案）
  - [x] SubTask 5.2: 运行相关后端测试，确认不回归
  - [x] SubTask 5.3: 记录根因、改动文件与修复前后对比

- [x] Task 6: 第 2–10 轮闭环测试（每轮 20 个新场景）
  - [x] SubTask 6.1: 每轮生成未使用过的新场景变体并运行，产出轮次报告
  - [x] SubTask 6.2: 每轮按 P0/P1 结果决定是否修复；修复后必须用新场景复验
  - [x] SubTask 6.3: 记录每轮通过率、缺陷类别与修复项，观察是否收敛

- [x] Task 7: 第 11–20 轮收敛验证（每轮 20 个新场景）
  - [x] SubTask 7.1: 继续使用新场景验证，不以固定用例刷通过率
  - [x] SubTask 7.2: 确认最后 5 轮 P0 硬性违规为 0，P1 通过率稳定达标
  - [x] SubTask 7.3: 第 20 轮结束后停止测试，不再追加轮次

- [x] Task 8: 最终报告与整体回归
  - [x] SubTask 8.1: 汇总 20 轮通过率趋势、P0/P1 缺陷清单、修复记录、残余风险与建议
  - [x] SubTask 8.2: 若修改过后端代码，运行后端测试确认全部通过
  - [x] SubTask 8.3: 最终报告落盘到 `data/eval-reports/`（不含密钥），并向用户反馈摘要

# Task Dependencies
- Task 2 依赖 Task 1
- Task 3 依赖 Task 1、Task 2
- Task 4 依赖 Task 1、Task 2、Task 3
- Task 5 依赖 Task 4
- Task 6 依赖 Task 5（若第 1 轮无缺陷则依赖 Task 4）
- Task 7 依赖 Task 6
- Task 8 依赖 Task 7
