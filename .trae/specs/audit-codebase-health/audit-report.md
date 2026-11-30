# 代码审计报告（1.0.0）

审计对象：`d:\资料\my-project\YuE2_Karaoke_Station`，分支 `main`，提交 `d52cb73`，版本 `1.0.0`。
审计方式：只读静态审查 + 现有自动化测试 + 浏览器运行时观测 + 安装包产物检查。审计过程未修改仓库代码，未调用 RunningHub/LLM 付费接口，未使用正式用户数据。

## 1. 基线与环境

| 项目 | 值 |
| --- | --- |
| 操作系统 | Windows（PowerShell 5） |
| 后端 | FastAPI，测试解释器 Python 3.14，68 项单测 |
| 前端 | Svelte 5 + TypeScript，28 项测试，svelte-check |
| Electron | 主进程 `electron/main.cjs`，11 项测试 |
| 开发端口 | 后端 8765，Vite 5173（`strictPort`） |
| 运行时审计隔离 | 后端 8775 + Vite 5175 + Edge Headless CDP 9333，临时数据目录 `%TEMP%\yue2-audit-data` |
| 打包产物 | `release/YuE2-Karaoke-Station-1.0.0-setup.exe`（未签名） |

**基线测试结果**

- `npm run test:backend`：68/68 通过。
- `npm --prefix frontend test`：28/28 通过。
- `npm run check`：0 errors / 0 warnings。
- `npm run test:electron`：11/11 通过。
- `npm run smoke:packaged`：本轮因本机安装版占用 8765 未重复执行；1.0.0 构建时的打包冒烟（独立端口 8799）已通过。

## 2. 审计维度与结论

| 维度 | 方法 | 结论 |
| --- | --- | --- |
| 后端结构与行为 | 阅读 main/job/assistant/alignment/archive 等模块；运行 68 项测试；临时脚本注入异常时序 | 主路径与原子写测试扎实；发现并发删除、无限重试、损坏配置等 9 项 |
| 前端结构与状态 | 阅读 App、store、Chat/History/Player 组件；运行 28 项测试与类型检查 | 纯逻辑覆盖好；发现会话切换竞态、SSE 截断、刷新乱序等 8 项 |
| 浏览器运行时 | Edge Headless + CDP 采集控制台/异常/网络，隔离端口执行首页、历史、设置、播放、缺歌词场景 | 功能会话 0 未处理异常、0 意外 4xx/5xx、0 CSP 违规；发现非默认端口 CORS 阻断与英文错误提示 |
| Electron 运行时 | 阅读主进程与桌面歌词；运行 11 项测试；检查产物与签名 | 安全配置与 IPC 校验良好；发现单实例、端口仲裁、进程树清理等 7 项 |
| 构建与安装包 | 检查 package.json、NSIS 配置、release 产物、冒烟脚本 | 资源齐全、可构建；发现端口硬编码、未签名、卸载残留等 2 项 |

## 3. 严重度定义

- **P0**：无法启动、崩溃、数据丢失/损坏、密钥泄露、核心流程完全不可用。
- **P1**：核心流程高概率失败或产生错误结果。
- **P2**：可感知缺陷、兼容性问题或异常路径风险，有绕行方式。
- **P3**：可维护性、测试缺口、低风险优化。

**统计：P0 0 项，P1 2 项，P2 15 项，P3 10 项，共 27 项。**

---

## 4. P1 缺陷

### A-01 流式回答在切换会话时串写

- **位置**：`frontend/src/lib/ChatPanel.svelte:278-295`（loadConversation）、`:329-337`（同步切换）、`:359-393`（send/processEvent）。
- **复现**：发送消息后，在流式回答结束前切换历史会话或新建对话。`loadConversation` 只中止 `restoreController`，不中止正在进行的 `activeController`；SSE 回调继续把 delta/tool 写入新的 `messages`；结束时 `send` 用旧流返回的 id 覆盖 `conversationId`。
- **证据**：代码路径无“轮次/会话”守卫；`processEvent` 直接修改当前数组。组件测试缺失，属静态确认。
- **影响**：两个会话的内容互相污染，下一轮消息可能落错会话，历史记录不可信。
- **根因**：缺少 turn token（会话 id + 请求 id）校验；切换入口未受 `busy` 限制。
- **修复**：为每轮请求生成 token，`processEvent` 仅在 token 匹配时写入；切换/删除会话前中止当前流；`send` 仅在会话未变化时提交返回的 `conversationId`。
- **回归**：双会话 + 可暂停 SSE 的组件测试，断言切换后不交叉写入、下一轮 `conversation_id` 正确。

### A-02 sidecar 固定 8765 且无身份校验

- **位置**：`electron/main.cjs:9`、`:35-80`；`electron/main.cjs:195-207`。
- **复现**：8765 被旧版/孤儿后端或其他程序占用时启动应用。新 sidecar 绑定失败，渲染进程仍连接 8765 上未知进程。
- **证据**：`backendPort = process.env.KARAOKE_BACKEND_PORT || '8765'`；启动后仅轮询 `/api/health`，未校验应用身份/版本/数据目录。
- **影响**：界面可能读写旧版本或错误数据目录；设置保存（含 API Key）会发往占端口的进程；sidecar 崩溃后无重启与可见告警。
- **根因**：端口与后端实例生命周期未受控。
- **修复**：主进程动态选择空闲端口并传给 sidecar/渲染进程；`/api/health` 返回应用标识与版本，启动前校验；增加启动失败对话框和有限重试。
- **回归**：预占端口、启动坏 sidecar、杀死 sidecar 三种场景。

---

## 5. P2 缺陷

### A-03 缺少单实例锁

- **位置**：`electron/main.cjs:210-261`（全仓无 `requestSingleInstanceLock`）。
- **复现**：连续双击快捷方式或同时启动安装版与另一拷贝。
- **影响**：多个窗口共享同一用户数据目录；第一个实例退出后，第二个实例失去后端；桌面歌词位置文件被多进程频繁写入。
- **修复**：申请单实例锁，`second-instance` 时聚焦已有主窗并退出新进程。
- **回归**：双开断言仅 1 主窗、1 sidecar。

### A-04 云端查询异常无限重试

- **位置**：`backend/app/job_service.py:288-300`。
- **复现**：FakeClient 连续抛 `RunningHubError("HTTP 401")`，5 次轮询后任务仍为 `running`。
- **证据**：`except Exception` 统一写“查询暂时失败，将自动重试”，无终态、无次数上限、无日志。
- **影响**：Key 失效、工作流删除等永久错误使用户永久看到“生成中”，并持续请求云端，错误原文回显到任务接口。
- **修复**：区分 4xx/鉴权/参数错误为终态 `failed`；瞬时错误设置最大重试次数并记录日志。
- **回归**：401 后 N 次内进入 failed；瞬时错误仍可恢复。

### A-05 删除歌曲与生成 worker 竞态

- **位置**：`backend/app/library.py:248-258`；`backend/app/job_service.py:201-214,246-279,313-332`。
- **复现**：对提交中/运行中歌曲执行 DELETE，或注入“删除发生在 poll 检查之后、归档之前”。
- **证据**：DELETE 仅对 running 且已有 task_id 的任务尝试取消；取消异常被 `except Exception: pass` 吞掉；`_poll` 的 running 检查与归档之间无锁。实测提交飞行中删除会产生云端任务但 jobs.json 无记录；注入时序后已删歌曲目录被重新写回并出现在曲库。
- **影响**：付费任务失去跟踪、已删歌曲“复活”。
- **修复**：删除先写入 cancelled 标记并阻断后续提交/归档；对目录使用删除令牌或代际号；取消失败显式返回错误。
- **回归**：提交中删除、poll 与归档之间删除、取消失败三条用例。

### A-06 任务落盘失败仍保留内存任务

- **位置**：`backend/app/job_service.py:133-145`。
- **复现**：patch `_save_locked` 抛 OSError 后调用 create。接口返回 500，但任务已写入 `self._jobs`，worker 仍会提交云端。
- **影响**：用户重试产生重复付费任务；磁盘异常时状态不一致。
- **修复**：保存失败时回滚内存条目并抛出；或先持久化再入队。
- **回归**：保存失败后队列为空、无提交调用。

### A-07 歌词 retry 清空已对齐结果

- **位置**：`backend/app/alignment_service.py:66-69`；`backend/app/archive.py:154-181`。
- **复现**：歌曲已 `ready` 且仍在队列时调用 `/api/songs/{id}/lyrics/retry`。接口返回成功，但 manifest 被改为 `pending` 且 `lines=[]`，LRC 文件仍在盘上。
- **影响**：重复点击或启动重排队后歌词“消失”，界面与磁盘不一致。
- **修复**：已在队列或处理中的 retry 直接返回；只有失败状态才重置。
- **回归**：队列中 retry 不写盘；失败 retry 正常重排。

### A-08 settings.json 损坏导致全站 500

- **位置**：`backend/app/settings_store.py:73-76`。
- **复现**：将 `settings.json` 写入 `{broken` 后请求 `/api/settings`、`/api/alignment/device`，均 500；PUT 无法修复。
- **影响**：生成、助手、算力切换全部不可用，只能手工删文件。
- **修复**：解析失败时备份损坏文件并回退默认值（或返回可修复错误）；PUT 可覆盖修复。
- **回归**：损坏文件下 GET/PUT 自愈，原文件保留为 `.bak`。

### A-09 新对话后重选上一会话不加载

- **位置**：`frontend/src/lib/ChatPanel.svelte:329-350,395-405`。
- **复现**：会话 A 已加载 → 点“新对话” → 再点历史 A。
- **证据**：`newConversation` 只清 `conversationId`，未清 `_lastSyncId`（仍为 A）；再次同步 A 时首条件 `A !== A` 为假，不触发加载。
- **影响**：界面空白但历史项高亮，继续发送会新建会话，产生碎片会话。
- **修复**：新对话时同步重置 `_lastSyncId`，或改为仅以 `syncConversationId !== conversationId` 驱动加载。
- **回归**：覆盖“新对话后重选上一会话”。

### A-10 SSE 截断被当作成功

- **位置**：`frontend/src/lib/assistantApi.ts:127-149`；`ChatPanel.svelte:368-393`。
- **复现**：服务端在 `message.complete` 前关闭流（网络中断/后端重启）。
- **证据**：循环 `done` 后直接 return，不检查完成事件，也不 cancel reader；UI 仅结束 streaming 状态。
- **影响**：截断回答被当成完整结果，用户无感知、无重试入口。
- **修复**：记录 complete/error 事件，缺失时抛出可重试错误；`finally` 中 cancel reader。
- **回归**：mock 只发 delta 后关闭，断言报错且状态可重试。

### A-11 曲库刷新复用已中止的请求

- **位置**：`frontend/src/lib/playerStore.ts:172-184`。
- **复现**：连续两次刷新，或后端响应慢于 3 秒。
- **证据**：先 abort 旧请求，再检查 `refreshPromise` 并返回该已中止 Promise；调用方拿不到新数据。ChatPanel 早退分支还遗漏 `clearTimeout`。
- **影响**：曲库/任务静默不更新，删除后的歌曲可能残留到下次轮询；定时器泄漏。
- **修复**：先判断是否复用；创建 controller 与超时只在真正发请求时执行；所有返回路径清理定时器。
- **回归**：慢 fetch 下连续刷新，断言请求次数与最终数据。

### A-12 历史刷新响应乱序覆盖

- **位置**：`frontend/src/lib/HistoryPanel.svelte:20-30,96-100`；`App.svelte:175-185`。
- **复现**：`message.complete`、新建会话、会话切换连续触发 revision，两个刷新请求逆序返回。
- **影响**：旧响应覆盖新列表，已删除会话重现，高亮与内容不一致。
- **修复**：为刷新增加序号或 AbortController，丢弃过期响应。
- **回归**：两个延迟响应逆序 resolve，断言最新结果胜出。

### A-13 退出时不杀进程树，遗留 torch/demucs

- **位置**：`electron/main.cjs:82-92,266-270`；`backend/app/aligner_bridge.py:169-178`；`alignment_service.py:327-333`。
- **复现**：歌词对齐进行中退出应用。
- **证据**：主进程仅 `child.kill('SIGTERM')`；Windows 不杀孙进程；后端 lifespan 只 join 线程 5 秒；2 秒 SIGKILL 定时器 `unref`，退出后不执行。实测 close 后 demucs/whisper 子进程仍存活。
- **影响**：残留进程持续占用 CPU/GPU 和模型文件；残留后端可能占住固定端口，放大 A-02。
- **修复**：Windows 使用 Job Object 或 `taskkill /T /F` 并等待进程树结束；worker 保存 Popen 句柄并在关闭时 terminate/kill。
- **回归**：对齐中退出后无 python/torch 子进程残留。

### A-14 桌面歌词位置写入异常冒泡主进程

- **位置**：`electron/desktopLyricsStore.cjs:26-36`；`electron/desktopLyrics.cjs:185,256-275`。
- **复现**：磁盘满、杀软/同步盘锁文件时拖动歌词窗（约每 250ms 写入）。
- **证据**：`save()` 无 try/catch；实测父路径为文件时写入抛 `EEXIST`。
- **影响**：主进程未捕获异常，可能弹错误框或中断退出流程；拖动期间反复触发。
- **修复**：写盘失败降级为内存态并记录日志，不向事件回调抛错。
- **回归**：只读/占位文件下拖动不崩溃。

### A-15 启动/页面加载失败无提示且窗口自锁

- **位置**：`electron/main.cjs:52-55,195-207`；`electron/desktopLyrics.cjs:151-198,307-311`。
- **复现**：打包缺 backend、asar/dist 损坏、spawn ENOENT、歌词页加载失败。
- **证据**：缺 exe 仅 `console.error` 后 return；`loadFile/loadURL` 无 `did-fail-load`/`render-process-gone`；歌词窗先赋值再加载，失败后 `show()` 永远复用坏窗口。
- **影响**：空白窗口或永久离线，用户无诊断信息与重试入口。
- **修复**：加载失败显示错误页/对话框并写日志；失败销毁窗口以便重建。
- **回归**：删改资源后启动应显示可操作错误。

### A-16 非 5173 开发端口被 CORS/CSP 阻断

- **位置**：`backend/app/main.py:118-129`；`frontend/index.html:8`。
- **复现**：Vite 使用 5175、后端 8775 启动。`/api/health`、`/api/songs`、`/api/settings`、`/api/assistant/conversations`、`/api/alignment/*` 全部因 CORS 失败；新建会话的 OPTIONS 返回 400。
- **证据**：`allow_origins` 仅 5173/localhost:5173/null；CSP 的 `connect-src` 同样写死 5173。浏览器控制台为 `No 'Access-Control-Allow-Origin'` / `net::ERR_FAILED`。
- **影响**：任何非默认端口的开发/隔离实例不可用（打包 Electron origin 为 null，不受影响）。属于开发与测试兼容性缺陷。
- **修复**：CORS 使用 `allow_origin_regex=r"^http://(127\.0\.0\.1|localhost):\d+$"` 或环境变量白名单；CSP 的 ws 源改为 `ws://127.0.0.1:*`。
- **回归**：8775+5175 下服务已连接、曲库与设置接口 200、无 CORS 报错。

### A-17 曲库/设置仍显示英文 Failed to fetch

- **位置**：`frontend/src/lib/playerStore.ts:195`；`frontend/src/lib/ServiceSettingsDialog.svelte:38`。
- **复现**：后端停止或未就绪时刷新页面。
- **影响**：顶部提示已中文化，但曲库与设置仍显示技术英文，提示不一致。
- **修复**：抽公共 safeFetch 或复用 `assistantApi` 的网络错误归一化，统一输出“无法连接本机服务，请确认服务已启动”。
- **回归**：停后端后两处均显示中文兜底。

---

## 6. P3 缺陷（汇总）

| 编号 | 位置 | 触发 / 证据 | 根因 | 修复建议 |
| --- | --- | --- | --- | --- |
| A-18 | `HistoryPanel.svelte:129-158,293-297` | 用 Tab 导航或触屏删除：`.hp-item-del{display:none}` 仅 `:hover` 显示，且删除元素嵌在 `<button>` 内 | hover-only 样式与非法嵌套交互元素 | 删除按钮移出 item，`:focus-within` 显示 |
| A-19 | `ServiceSettingsDialog.svelte:100-110`；`PlayerControls.svelte:39-66` | 打开设置后焦点落在对话框空白 div，按 Space：全局 keydown 仅跳过 input/button 等，div 不跳过 | 无初始焦点/焦点陷阱，快捷键未判断 `aria-modal` | 聚焦对话框、加焦点陷阱，快捷键判断 `aria-modal` |
| A-20 | `DesktopLyricsControls.svelte:28-36,71-131`；`desktopLyricsStore.cjs:26-43` | 快速拖动字号/透明度：每次 input 直接 IPC，`save()` 同步写盘 | 无防抖/序号，IPC 与磁盘写未串行化 | 本地即时 + change 提交或序号合并，写盘防抖 |
| A-21 | `job_service.py:377-383` | 注入持久化异常：worker 捕获后 `except Exception: pass`，无日志 | 异常被静默吞掉 | `logger.exception` 并补线程存活测试 |
| A-22 | `assistant_tools.py:366-371` | 纯器乐歌曲传非 full cot：错误文案是普通字符串，用户看到 `cot={payload.get('cot')}` | 字符串未使用 f-string | 改 f-string 并加断言 |
| A-23 | `library.py:156-185`；`main.py:214-220` | 实测 `bytes=0-1,4-5` 返回 416；DELETE 不存在歌曲返回 200；failed 歌曲 `/audio` 返回 409“尚未生成完成” | Range/资源语义分支不完整 | 多段 Range 回 200；未知资源 404；区分 409 文案 |
| A-24 | `runninghub_client.py:227-232`；`settings_store.py:150` | 取消回退 URL 中出现 `apiKey` 路径段；settings.json 明文，Windows `os.chmod(0o600)` 不改 ACL | 密钥传输与存储方式不安全 | Key 改走头部/正文；Windows 使用 ACL/DPAPI |
| A-25 | `electron/tests/packaged.smoke.cjs:14-15,120,252-270` | 本机 8765 被安装版占用时运行冒烟：脚本仍连接 8765/9337 | 端口与调试端口硬编码 | 动态空闲端口 + 随机 CDP + 启动前占用检测 |
| A-26 | `package.json:26-75`；`main.cjs:28-33` | `Get-AuthenticodeSignature` 显示 NotSigned；无 electron-updater 依赖；NSIS 未配置删数据；portable 未用 `PORTABLE_EXECUTABLE_DIR` | 分发与数据生命周期未配置 | 签名与更新提示；卸载询问删数据；portable 数据随 exe |
| A-27 | `aligner_bridge.py:21-62` | 干净机器仅安装 `py -3.11`：候选路径与 `shutil.which("python3.11")` 均找不到 | 解释器发现范围过窄 | 增加 py launcher/注册表探测，并在 UI 声明前置条件 |

---

## 7. 修复计划

### 批次 1：P1，立即处理

| 项 | 文件 | 要点 | 风险/回滚 |
| --- | --- | --- | --- |
| A-01 | ChatPanel、assistantApi | 引入 turn token；切换前中止流；提交会话 id 前校验轮次 | 仅影响聊天状态层；可保留旧路径开关回滚 |
| A-02 | main.cjs、backend main | 单实例锁 + 动态端口 + health 身份校验 + 失败对话框 | 涉及启动链路，需打包冒烟；回滚恢复固定端口 |

验收：双开仅一个窗口；预占端口时可诊断失败；会话切换不串写。

### 批次 2：P2，稳定性

- 后端状态一致性：A-04、A-05、A-06、A-07、A-08。
- 进程与窗口生命周期：A-13（进程树）、A-14（写盘降级）、A-15（错误页与重建）。
- 前端状态：A-09、A-10、A-11、A-12。
- 开发与提示：A-16（CORS/CSP 端口解耦）、A-17（错误中文化）。

每项先补失败用例再修复；不改动无关模块，不做顺带重构。

### 批次 3：P3，按排期

A-18 至 A-27，优先 A-20（写盘频率）与 A-24（密钥面），其余随版本迭代。

### 明确不做

- 不新增生成、歌词编辑或助手能力。
- 不重构整体架构，不替换现有状态管理方案。
- 不修改正式用户数据，不调用付费接口。

---

## 8. 修复后自动验证计划

### 8.1 现有验证入口

```text
npm run test:backend          # 批次 1 后 68；批次 2 后 82；批次 3 后 95，全绿
npm --prefix frontend test    # 批次 1 后 31；批次 2 后 43；批次 3 后 47，全绿
npm run check                 # svelte-check 0/0
npm run test:electron         # 批次 1 后 14；批次 2 后 25；批次 3 后 29，全绿
npm run smoke:packaged        # 需先释放 8765/9337，或改用动态端口
```

### 8.2 需新增的回归用例

| 缺陷 | 测试层级 | 用例 |
| --- | --- | --- |
| A-01 | 前端逻辑/组件 | 双会话 + 可暂停 SSE，切换后无交叉写入，下一轮会话 id 正确 |
| A-02 | Electron 集成 | 双开、预占 8765、sidecar 启动失败、health 身份不匹配 |
| A-03 | Electron 集成 | 双开仅 1 主窗与 1 sidecar |
| A-04 | 后端单测 | 401 在 N 次内 failed；瞬时错误可恢复 |
| A-05 | 后端单测 | 提交中删除、poll/归档间删除、删后不复活 |
| A-06 | 后端单测 | 落盘失败回滚，队列为空且无提交 |
| A-07 | 后端单测 | 队列中 retry 不改 manifest |
| A-08 | 后端单测 | 损坏 settings 自愈并保留 `.bak` |
| A-09 | 前端逻辑 | 新对话后重选上一会话可加载 |
| A-10 | 前端逻辑 | SSE 缺 complete 时报错 |
| A-11 | 前端逻辑 | 慢 fetch 连续刷新请求数与结果正确 |
| A-12 | 前端逻辑 | 逆序响应时新结果胜出 |
| A-13 | Electron 集成 | 对齐中退出无 python/torch 残留 |
| A-14 | Electron 单测 | 写入失败不抛到事件回调 |
| A-15 | Electron 集成 | 资源缺失时显示错误页且可重建 |
| A-16 | 后端接口 | 5175 origin 的 CORS 预检与 GET/PUT 通过 |
| A-17 | 前端逻辑 | 网络失败显示中文提示 |

组件测试基础设施目前缺失。建议先抽出纯状态模块（流轮次、历史刷新序列）用现有 `node:test` 覆盖，避免为审计引入大型测试框架。

### 8.3 浏览器运行时审计脚本

建议新增 `npm run audit:runtime`：

1. 动态分配后端与 Vite 端口，使用 `%TEMP%` 数据目录。
2. 启动 Edge/Chrome headless + CDP，监听 console、异常、`Network.responseReceived >= 400`、CSP。
3. 执行固定场景：首页、历史切换、新对话、设置读取与保存、选歌播放/暂停/seek、歌词缺失。
4. 断言：无未处理异常；无意外 4xx/5xx（`/api/songs/*/lyrics` 未生成 LRC 的 404 允许）；无 CORS/CSP 违规；轮询频率符合预期。
5. 结束清理进程与临时目录，`git status` 不得出现数据改动。

### 8.4 打包冒烟

- 端口与 CDP 动态分配，启动前做占用检测。
- 冷启动等待后端健康并校验身份。
- 覆盖设置保存、曲库/播放偏好恢复、桌面歌词同步与恢复。

### 8.5 统一入口

新增 `npm run verify:all`，按顺序执行：
`test:backend` → `frontend test` → `check` → `test:electron` → `smoke:packaged` → `audit:runtime`。
任一步失败即非零退出并汇总失败项；全程禁止付费接口，使用临时数据目录。

---

## 9. 未能验证项

- 安装/覆盖升级/卸载、SmartScreen 与真实签名行为（未在本轮执行安装器）。
- Electron 桌面歌词的置顶、拖动穿透、跨窗口同步（浏览器环境无 `window.karaoke`）。
- 真实 RunningHub 生成与 LLM 对话（按审计约束未调用付费接口）。
- SSE 断连时后端是否持久化未完成消息（需网络故障注入）。
- 非默认端口在打包 `file://`（origin `null`）下的 CORS/CSP 行为。

## 10. 复现与清理

- 代码级结论已逐条回看对应文件与行号复核；运行时结论来自隔离实例的 CDP 事件记录。
- 审计使用 `%TEMP%` 数据目录与独立端口 8775/5175，未触碰正在运行的 8765/5173 实例。
- 审计临时脚本、浏览器配置与数据目录已删除；仓库仅有本次新增的规格文档与报告，无代码或 `data/` 改动。

## 11. 批次 1 修复记录

### A-01 会话串写（已修复）

- 新增 [streamGuard.ts](file:///d:/资料/my-project/YuE2_Karaoke_Station/frontend/src/lib/streamGuard.ts)：每轮请求分配递增令牌，切换会话时令牌失效。
- [ChatPanel.svelte](file:///d:/资料/my-project/YuE2_Karaoke_Station/frontend/src/lib/ChatPanel.svelte)：切换会话前中止当前流并清空 busy；SSE 回调只在令牌有效时写入；返回的会话 id 仅在会话未被切换时提交。
- 新增 3 项 `streamGuard` 单测，前端测试 31 项全部通过，svelte-check 0 错误。
- 隔离运行验证：在新建会话中启动可控 SSE 流，700ms 后切换到另一历史会话，等待流结束；旧流文本未出现在目标会话，切换后输入框恢复可用，无错误提示。

### A-02 端口与实例仲裁（代码完成，打包验证中）

- [main.cjs](file:///d:/资料/my-project/YuE2_Karaoke_Station/electron/main.cjs)：打包模式使用系统分配的空闲端口；启动前轮询 `/api/health` 并校验 `service=karaoke-backend`；20 秒未就绪时弹窗提示并退出。
- 新增单实例锁：第二次启动只聚焦已有窗口，不再创建第二套 sidecar；开发模式（`ELECTRON_RENDERER_URL`）豁免，避免与安装版互相阻塞。
- 新增 [backendRuntime.cjs](file:///d:/资料/my-project/YuE2_Karaoke_Station/electron/backendRuntime.cjs)：健康响应校验与空闲端口分配；3 项单测通过，Electron 测试 14 项全部通过。
- 隔离运行验证：开发模式启动后 `backend_url` 指向指定隔离端口，健康检查通过，界面显示“本机服务已连接”。
- 打包运行验证：不设置 `KARAOKE_BACKEND_PORT` 启动 `win-unpacked`，应用自动选择 65299 端口，`/api/health` 返回 `service=karaoke-backend`，界面正常连接；退出后 65299 与 9331 均已释放，无残留进程。
- 单实例验证：安装版 1.0.0 运行时启动新的打包实例，新进程立即退出，符合单实例锁预期；双开聚焦行为因当前环境存在安装版占用，未做无冲突实测。
- 测试隔离：支持 `--user-data-dir` 在申请锁前覆盖用户数据目录；打包冒烟设置 `KARAOKE_SMOKE=1` 跳过单实例锁，避免与正在运行的正式实例互相阻塞。

## 12. 批次 2 修复记录

批次 2 覆盖全部 P2（A-04 至 A-17，A-03 已在批次 1 完成），按“先补失败用例再修复、不做顺带重构”执行。

### 后端状态一致性

| 项 | 修复内容 | 回归用例 |
| --- | --- | --- |
| A-04 | [runninghub_client.py](file:///d:/资料/my-project/YuE2_Karaoke_Station/backend/app/runninghub_client.py) 新增 `RunningHubPermanentError` 与 `is_permanent_error()`（4xx 除 408/429 视为永久）；[job_service.py](file:///d:/资料/my-project/YuE2_Karaoke_Station/backend/app/job_service.py) 对永久错误直接置 failed，瞬时错误累计 `query_failures`，达到 `MAX_QUERY_RETRIES=5` 停止并置 failed；[models.py](file:///d:/资料/my-project/YuE2_Karaoke_Station/backend/app/models.py) 增加该字段 | `test_runninghub`、`test_jobs` |
| A-05 | [job_service.py](file:///d:/资料/my-project/YuE2_Karaoke_Station/backend/app/job_service.py) 新增 `delete_song_jobs/_cancel_cloud_locked/_discard_locked/_archive_if_active`，删除后任务不会被 poll/归档复活；[library.py](file:///d:/资料/my-project/YuE2_Karaoke_Station/backend/app/library.py) 先删任务再删目录；[main.py](file:///d:/资料/my-project/YuE2_Karaoke_Station/backend/app/main.py) 删除冲突返回 409 而非 500 | `test_library`、`test_jobs` |
| A-06 | 任务落盘失败时回滚内存任务与队列，不保留不可见任务 | `test_jobs` |
| A-07 | [alignment_service.py](file:///d:/资料/my-project/YuE2_Karaoke_Station/backend/app/alignment_service.py) 的 `retry` 在已排队或 processing 时直接返回，不清空既有对齐结果 | `test_alignment` |
| A-08 | [settings_store.py](file:///d:/资料/my-project/YuE2_Karaoke_Station/backend/app/settings_store.py) 损坏配置改名 `settings.json.corrupt-<时间戳>` 后回退默认值，接口不再 500 | `test_settings` |

### 前端状态

| 项 | 修复内容 | 回归用例 |
| --- | --- | --- |
| A-09 | [ChatPanel.svelte](file:///d:/资料/my-project/YuE2_Karaoke_Station/frontend/src/lib/ChatPanel.svelte) 在 `syncConversationId` 变为 null 时重置 `_lastSyncId`，新对话后可重选上一会话并加载 | `assistantApi.test.mjs` 配套逻辑验证 |
| A-10 | [assistantApi.ts](file:///d:/资料/my-project/YuE2_Karaoke_Station/frontend/src/lib/assistantApi.ts) 仅在收到 `message.complete` 或 `error` 时视为成功，否则抛出可重试错误；`finally` 取消 reader | `assistantApi.test.mjs` |
| A-11 | [playerStore.ts](file:///d:/资料/my-project/YuE2_Karaoke_Station/frontend/src/lib/playerStore.ts) 曲库刷新使用独立取消与顺序保证；`ChatPanel` 复用进行中的任务刷新，`force` 仅在必要时触发 | `playerStore.refresh.test.mjs` |
| A-12 | 新增 [latestOnly.ts](file:///d:/资料/my-project/YuE2_Karaoke_Station/frontend/src/lib/latestOnly.ts)，[HistoryPanel.svelte](file:///d:/资料/my-project/YuE2_Karaoke_Station/frontend/src/lib/HistoryPanel.svelte) 以令牌门丢弃过期响应 | `latestOnly.test.mjs` |
| A-16 | [index.html](file:///d:/资料/my-project/YuE2_Karaoke_Station/frontend/index.html) CSP 的 `connect-src`/`media-src` 放开到 `http://127.0.0.1:*` 与 `ws://127.0.0.1:*` | 运行时实测见下 |
| A-17 | 新增 [apiErrors.ts](file:///d:/资料/my-project/YuE2_Karaoke_Station/frontend/src/lib/apiErrors.ts)，曲库、历史、设置与任务刷新统一中文网络错误提示 | `apiErrors.test.mjs` |

### 进程与窗口生命周期

| 项 | 修复内容 | 回归用例 |
| --- | --- | --- |
| A-13 | 新增 [processTree.cjs](file:///d:/资料/my-project/YuE2_Karaoke_Station/electron/processTree.cjs)：Windows 用 `taskkill /PID <pid> /T /F`，其他平台 SIGTERM 后宽限期再 SIGKILL；[main.cjs](file:///d:/资料/my-project/YuE2_Karaoke_Station/electron/main.cjs) 统一走该入口 | `processTree.test.cjs` |
| A-14 | [desktopLyricsStore.cjs](file:///d:/资料/my-project/YuE2_Karaoke_Station/electron/desktopLyricsStore.cjs) 写盘失败降级，不向事件回调冒泡 | `desktopLyricsSettings.test.cjs` |
| A-15 | 新增 [windowErrors.cjs](file:///d:/资料/my-project/YuE2_Karaoke_Station/electron/windowErrors.cjs) 处理 `did-fail-load` 与 `render-process-gone` 并给出可读信息；桌面歌词窗口失败后销毁重建 | `windowErrors.test.cjs`、`desktopLyrics.test.cjs` |

### A-16 运行时实测（隔离实例）

- [main.py](file:///d:/资料/my-project/YuE2_Karaoke_Station/backend/app/main.py) CORS 改为 `allow_origins=["null"]` 加本机任意端口的 `allow_origin_regex`，不再写死 5173。
- 后端 8775 + Vite 5175 + `%TEMP%` 数据目录实测：

| 请求 | 结果 |
| --- | --- |
| `OPTIONS /api/assistant/conversations`，Origin `127.0.0.1:5175` / `localhost:5175` / `null` | 200，`access-control-allow-origin` 回显对应 Origin |
| 同上，Origin `http://evil.example.com` | 400，无 `access-control-allow-origin` |
| 首页 7 个接口（health/songs/conversations/jobs/alignment device/setup/settings）带 Origin `127.0.0.1:5175` | 全部 200 且回显 ACAO，无 4xx/5xx |
| Vite 返回的 CSP | `connect-src 'self' http://127.0.0.1:* ws://127.0.0.1:*`，`media-src` 同样覆盖 |

- 未完成项：浏览器控制台级验证未取得。Edge headless 在此环境启动即退出、9333 无法连接，TRAE 浏览器扩展连接被拒（10061），因此改用接口级状态码与 CORS 头作为替代证据；控制台未捕获异常与 CSP 违规行为仍需在可用浏览器环境补测。

### 验证结果与遗留

- `npm run test:backend` 82 项通过；`npm --prefix frontend test` 43 项通过；`npm run check` 0 错误 0 警告；`npm run test:electron` 25 项通过。
- 临时数据目录、验证脚本与隔离服务已清理，`git status` 无 `data/` 或产物改动。
- 单文件规模：[ChatPanel.svelte](file:///d:/资料/my-project/YuE2_Karaoke_Station/frontend/src/lib/ChatPanel.svelte) 547 行、[playerStore.ts](file:///d:/资料/my-project/YuE2_Karaoke_Station/frontend/src/lib/playerStore.ts) 609 行，均低于 800 行硬上限且改动前已超过 500 行建议值，批次 2 未扩大拆分范围。

## 13. 批次 3 修复记录

批次 3 覆盖全部 P3（A-18 至 A-27）。除 A-26 中依赖证书、发布渠道与安装器实测的部分暂缓外，其余均已修复并回归。

### 后端

| 项 | 修复内容 | 回归用例 |
| --- | --- | --- |
| A-21 | [job_service.py](file:///d:/资料/my-project/YuE2_Karaoke_Station/backend/app/job_service.py) 后台线程异常改为 `logger.exception` 记录，线程继续下一轮 | 线程存活、异常后继续轮询 2 例 |
| A-22 | [assistant_tools.py](file:///d:/资料/my-project/YuE2_Karaoke_Station/backend/app/assistant_tools.py) 纯器乐 cot 校验文案改为 f-string，显示实际 cot 值 | 断言消息含 `cot=off` |
| A-23 | [library.py](file:///d:/资料/my-project/YuE2_Karaoke_Station/backend/app/library.py)：多段 Range 忽略 Range 返回完整 200（绕开 FileResponse 的多段 multipart 转换）；failed 音频 409 改为“歌曲生成失败，无法播放”；DELETE 不存在的歌曲返回 404 | HTTP 级 TestClient 3 例 |
| A-24 | [runninghub_client.py](file:///d:/资料/my-project/YuE2_Karaoke_Station/backend/app/runninghub_client.py) 取消不再回退到把 apiKey 拼进 URL 的接口，密钥只走请求体与 `Authorization`；[settings_store.py](file:///d:/资料/my-project/YuE2_Karaoke_Station/backend/app/settings_store.py) 在 Windows 用 `icacls /inheritance:r /grant:r` 收紧 `settings.json` ACL，成功路径缓存、失败仅告警 | 取消失败文案 2 例 + ACL 2 例 |
| A-27 | [aligner_bridge.py](file:///d:/资料/my-project/YuE2_Karaoke_Station/backend/app/aligner_bridge.py) 候选增加 `python`、Windows `py -3.11` 探测与注册表 `PythonCore\3.11\InstallPath`，仍以 3.11 + 三类依赖探测为准 | 候选去重、launcher、探测失败 3 例 |

### 前端

| 项 | 修复内容 | 回归 |
| --- | --- | --- |
| A-18 | [HistoryPanel.svelte](file:///d:/资料/my-project/YuE2_Karaoke_Station/frontend/src/lib/HistoryPanel.svelte) 历史项改为 `div[role=button]`，删除改为真实 `button`；`:focus-within` 显示删除按钮；删除按钮的键盘事件不再触发选中 | `npm run check` |
| A-19 | [ServiceSettingsDialog.svelte](file:///d:/资料/my-project/YuE2_Karaoke_Station/frontend/src/lib/ServiceSettingsDialog.svelte) 打开时聚焦对话框、Tab 焦点陷阱、关闭恢复原焦点；[PlayerControls.svelte](file:///d:/资料/my-project/YuE2_Karaoke_Station/frontend/src/lib/PlayerControls.svelte) 检测到 `[aria-modal="true"]` 时跳过全局快捷键 | `npm run check` |
| A-20 | 新增 [appearanceCoalesce.ts](file:///d:/资料/my-project/YuE2_Karaoke_Station/frontend/src/lib/appearanceCoalesce.ts)，桌面歌词外观 120ms 合并 IPC + 本地乐观更新，`change` 立即 flush | `appearanceCoalesce.test.mjs` 4 例 |

### Electron

| 项 | 修复内容 | 回归 |
| --- | --- | --- |
| A-20 | [desktopLyricsStore.cjs](file:///d:/资料/my-project/YuE2_Karaoke_Station/electron/desktopLyricsStore.cjs) 位置与外观改为 200ms 合并写盘并提供 `flush()`；窗口关闭、`before-quit`、控制器 `dispose` 均同步落盘 | 异步写盘与 flush 用例 |
| A-25 | [packaged.smoke.cjs](file:///d:/资料/my-project/YuE2_Karaoke_Station/electron/tests/packaged.smoke.cjs) CDP 与后端端口改为动态空闲端口（可用 `KARAOKE_SMOKE_CDP_PORT`/`KARAOKE_SMOKE_BACKEND_PORT` 覆盖），并保证两者不同 | `node --check` |
| A-26 | 新增 [runtimePaths.cjs](file:///d:/资料/my-project/YuE2_Karaoke_Station/electron/runtimePaths.cjs)；便携版在 `PORTABLE_EXECUTABLE_DIR` 下使用 `YuE2KaraokeData`，[main.cjs](file:///d:/资料/my-project/YuE2_Karaoke_Station/electron/main.cjs) 在 `--user-data-dir` 之后应用 | `runtimePaths.test.cjs` 3 例 |

### 验证结果与遗留

- `npm run test:backend` 95 项通过；`npm --prefix frontend test` 47 项通过；`npm run check` 0 错误 0 警告；`npm run test:electron` 29 项通过。
- A-23 的多段 Range、failed 音频 409、DELETE 404 均由 HTTP 级 TestClient 断言；A-24 的 URL 回退已删除，取消失败统一返回原因。
- 未执行：打包冒烟（需重新构建 win-unpacked）、便携版实机复制/移动验证、设置文件 ACL 的真机多用户观察。
- 暂缓（需外部条件）：A-26 代码签名（需证书）、electron-updater 自动更新（需发布渠道）、NSIS 卸载时询问删除数据（需安装器构建与实测）。
- 单文件规模：[test_alignment.py](file:///d:/资料/my-project/YuE2_Karaoke_Station/backend/tests/test_alignment.py) 499 行，其余改动文件均低于 500 行。

