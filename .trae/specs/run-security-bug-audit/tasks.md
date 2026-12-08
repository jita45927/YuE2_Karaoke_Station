# Tasks

- [x] Task 1: 建立审计分支与基线
  - [x] 从当前 `main` 创建并切换到 `audit/security-bug-review` 分支。
  - [x] 记录基线 commit、版本号、Python/Node 版本、依赖清单与测试命令。
  - [x] 运行基线：`npm run test:backend`、`npm --prefix frontend test`、`npm run check`、`npm run test:electron`，记录通过/失败与警告。
  - [x] 确认隔离运行方式：独立后端端口、独立 Vite 端口、临时用户数据目录。

- [x] Task 2: 后端功能缺陷审计
  - [x] 审查 `backend/app/main.py` 路由契约、请求模型校验、错误码与异常处理覆盖。
  - [x] 审查 `job_service.py` / `yue2_engine.py` 任务状态机、超时、重试上限、并发删除竞态、线程与子进程生命周期。
  - [x] 审查 `assistant_service.py` / `assistant_tools.py` 工具参数校验、生成指令判定、SSE 事件序列与失败路径。
  - [x] 审查 `library.py` / `archive.py` / `lrc.py` / `alignment_service.py` 的文件读写、原子性与异常降级。
  - [x] 对照 `backend/tests` 找出未覆盖的异常与边界分支，用最小临时脚本或单测复现。

- [x] Task 3: 后端安全风险审计
  - [x] 核对监听地址、`TrustedHostMiddleware`、CORS 白名单的实际暴露面与跨域/CSRF 可行性。
  - [x] 核对 API Key 存储位置、明文落盘、日志与错误响应脱敏、`GET /api/settings` 是否泄漏。
  - [x] 检查歌曲库删除/重命名/归档、模型下载、压缩包解压的路径遍历（含 zip slip）风险。
  - [x] 检查本地引擎与歌词对齐子进程、PowerShell 脚本的参数拼接与命令注入面。

- [x] Task 4: 前端状态与渲染审计
  - [x] 审查 `playerStore.ts` / `ChatPanel.svelte` / `HistoryPanel.svelte` 的轮询超时、请求取消、会话切换竞态与状态回滚。
  - [x] 审查 SSE 事件处理顺序、断流恢复、任务终态与前端显示一致性。
  - [x] 检查组件卸载后定时器、事件监听、AbortController 是否清理。
  - [x] 检查 `{@html}` / innerHTML / 动态样式等不可信内容注入路径（歌词、歌名、LLM 输出）的 XSS 面。

- [x] Task 5: Electron、构建与依赖审计
  - [x] 审查 `electron/main.cjs` / `desktopLyrics.cjs` 窗口生命周期、单实例、IPC 校验、`webPreferences` 安全基线。
  - [x] 检查 sidecar 端口占用、异常退出、孤儿进程与冷启动竞态。
  - [x] 执行依赖扫描：`npm audit`（含 frontend）、Python 依赖已知漏洞，区分生产依赖与开发依赖。
  - [x] 检查打包配置与脚本退出码、资源完整性、安装/卸载残留与未签名风险（只读核对，不做完整重打包）。

- [x] Task 6: 动态复现验证
  - [x] 在隔离端口与临时数据目录启动后端与前端，验证冷启动、历史切换、选歌播放、设置保存、任务状态刷新。
  - [x] 对 P0/P1 候选缺陷逐条构造复现，保存命令、输出或截图作为证据。
  - [x] 对安全候选逐条验证可利用性（如 CORS 跨域请求、路径穿越请求），不可利用的降级并记录理由。
  - [x] 采集控制台错误、意外 4xx/5xx，区分预期响应与真实异常。

- [x] Task 7: 汇总分级并产出审计报告
  - [x] 去重并按 P0–P3 排序，补齐复现步骤、证据、影响、根因（文件/函数/行）。
  - [x] 为每条缺陷给出文件级修复方案，明确不做的事与回归范围。
  - [x] 输出 `.trae/specs/run-security-bug-audit/audit-report.md`。

- [x] Task 8: 制定修复方案与测试验证方案
  - [x] 按 P0、P1、P2/P3 划分修复批次，标注风险、依赖与验收标准。
  - [x] 汇总现有验证命令，给出统一执行顺序与通过标准。
  - [x] 为发现缺口设计回归用例，确保不依赖付费接口、不污染正式数据。

- [x] Task 9: 复核与收尾
  - [x] 抽查 P0/P1 结论可复现，安全项均有可利用性判断。
  - [x] 确认未修改业务代码、未回滚用户改动、未污染正式数据目录。
  - [x] 依据 `checklist.md` 逐项核对并勾选。

# Task Dependencies
- Task 2、Task 3、Task 4、Task 5 依赖 Task 1，可并行执行。
- Task 6 依赖 Task 2 与 Task 3 的候选清单（可先行复现 P0/P1 与安全项）。
- Task 7 依赖 Task 2、3、4、5、6。
- Task 8 依赖 Task 7。
- Task 9 依赖 Task 8。
