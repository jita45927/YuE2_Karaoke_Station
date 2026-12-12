# YuE2 Karaoke Station

本机运行的音乐点歌台：和助手用自然语言聊着写歌，交给云端 RunningHub 或本机 YuE2 引擎生成，自动对齐歌词，并提供卡拉 OK 播放、桌面歌词与实时资源监视。

## 功能

- 助手对话写歌：自然语言描述 → 参数校验 → 生成提案 → 确认后提交云端 RunningHub 或本机 YuE2 → 自动下载/取回归档
- 助手工具集：生成、重新生成、查询状态、取消任务、播放/停止、读取歌曲信息、读取/改写 LRC、重新对齐歌词，共 10 个工具
- 下一步建议：每轮回复结束后附带最多 3 条可点击建议，点击即作为下一条提问发送（仅当前会话内显示）
- 批量提案：多个生成提案可加入批次一次性提交，也可整批取消
- 会话记忆：自动提取语言、曲风、人声、能量/BPM、常用时长与避免项，可在对话内查看与清空
- 双引擎手动切换：应用设置里选择云端或本机；本机可选 Q5_K_M / Q6_K / Q8_0 三种量化规格，按需下载
- 资源监视：“我的音乐”右侧实时显示 CPU、内存、显存三条横向占用条
- 歌词对齐：Demucs 分离人声 + Faster-Whisper 识别，生成 LRC；可在 CUDA / CPU 之间切换
- 曲库与播放器：导入 MP3/LRC、播放模式、均衡器、音量与进度恢复
- 桌面歌词：置顶穿透、拖动定位、字号/透明度/描边/颜色可调
- 历史对话与用量统计：会话持久化、切换与删除；设置页汇总大模型与生成任务的用量
- 全程本机存储，密钥只保留在本机后端

## 技术栈

| 层 | 技术 |
| --- | --- |
| 桌面外壳 | Electron 45 + 单实例锁 + 动态端口 sidecar |
| 前端 | Svelte 5 + TypeScript + Vite 7 |
| 后端 | FastAPI + Uvicorn + Pydantic |
| 本机推理 | yue-server（llama.cpp / GGUF，CUDA 加速）+ YuE2-3B 量化权重 |
| 歌词对齐 | Python 3.11 + torch + Demucs + Faster-Whisper（可选组件） |
| 打包 | electron-builder（portable / NSIS），PyInstaller 打包后端 |

## 目录结构

```text
backend/        FastAPI 后端：助手、任务、曲库、设置、用量、资源监视、歌词对齐，backend/tests 为单元测试
frontend/       Svelte 前端与前端单测，frontend/dist 为构建产物
electron/       Electron 主进程、预加载脚本、桌面歌词与打包冒烟
aligner/        Python 3.11 歌词对齐 worker
build/          构建中间产物；yue2-engine 为本地引擎运行库（不含模型）
scripts/        dev.ps1（开发环境）、web.ps1（网页版启动）、prepare-yue2-engine.ps1（复制引擎）
数据目录        开发态 ./data；安装版在 userData/data；便携版在 exe 同级 YuE2KaraokeData
  models/yue2   本机 YuE2 权重与 VAE；日志、会话、曲库也在 data 下
```

## 环境要求

- Windows 10/11（主要目标平台，脚本为 PowerShell）
- Node.js >= 22.12、npm
- Python 3.14（后端与构建）；歌词对齐另需 Python 3.11 + `torch`、`demucs`、`faster_whisper`
- 本机生成需要 NVIDIA 显卡且显存不低于 8 GB（应用启动任务前会校验，不足直接拦截）
- 可选 NVIDIA GPU（CUDA）用于加速歌词对齐

## 快速开始（开发）

推荐使用脚本一次性完成依赖安装与启动：

```powershell
powershell -ExecutionPolicy Bypass -File scripts\dev.ps1
```

脚本会创建 `.venv`、安装 `backend/requirements-dev.txt` 与 npm 依赖，并同时启动后端（8765）、Vite（5173）与 Electron。

手动方式：

```powershell
python -m venv .venv
.venv\Scripts\python.exe -m pip install -r backend\requirements-dev.txt
npm install
npm run dev
```

只想要网页版（不启动 Electron）：

```powershell
powershell -ExecutionPolicy Bypass -File scripts\web.ps1
```

## 常用脚本

| 命令 | 说明 |
| --- | --- |
| `npm run dev` | 后端 + Vite + Electron 联合调试 |
| `npm run dev:backend` | 仅启动后端（127.0.0.1:8765） |
| `npm run dev:renderer` | 仅启动 Vite 开发服务器 |
| `npm run build` | 构建前端产物到 `frontend/dist` |
| `npm run build:backend` | PyInstaller 打包后端到 `backend-dist` |
| `npm run prepare:engine` | 复制 `yue-server` 运行库到 `build/yue2-engine` |
| `npm run check` | svelte-check 类型检查 |
| `npm run test:backend` | 后端单元测试（unittest） |
| `npm --prefix frontend test` | 前端单元测试（node:test） |
| `npm run test:electron` | Electron 主进程单元测试 |
| `npm run smoke:electron` | 桌面歌词窗口冒烟 |
| `npm run dist:win` | 构建 portable 单文件版 |
| `npm run dist:win:installer` | 构建 NSIS 安装版 |
| `npm run release:checksums` | 为 `release` 产物生成 SHA256 校验文件 |
| `npm run smoke:packaged` | 对 `release/win-unpacked` 运行打包冒烟 |

## 服务配置

首次启动后在右上角进入“应用设置”，填写：

- 音乐生成引擎：云端 RunningHub 或本机 YuE2（手动切换）
- 本机模型规格：Q5_K_M / Q6_K / Q8_0（仅本机引擎生效）
- RunningHub：Workflow ID、API Key
- OpenAI 兼容大模型：Base URL、模型名、API Key

### 本机模型规格

| 规格 | 主模型文件 | 体积 | 说明 |
| --- | --- | --- | --- |
| Q5_K_M | `YuE2-3B-Q5_K_M.gguf` | 约 2.4 GB | 显存占用最低 |
| Q6_K | `YuE2-3B-Q6_K.gguf` | 约 2.7 GB | 质量与占用折中 |
| Q8_0 | `YuE2-3B-Q8_0.gguf` | 约 3.6 GB | 默认，质量最好 |

三种规格共用 `YuE2-Vae-F32.gguf`（约 0.5 GB）。选择后自动下载到数据目录 `models/yue2`，已下载的规格不会重复下载；切换规格时会停止空闲中的引擎，下次生成按新权重重新加载，旧权重文件保留、不自动删除。设置页会显示每个规格是否已下载及下载进度，失败可重试。

模型下载完成前不能提交本地生成。安装包只包含引擎运行库（`yue2-engine`），不包含模型。

### 助手能力

- **工具调用**：生成/重新生成音乐、查询状态、取消任务、播放/停止、读取歌曲信息、读取/改写 LRC、重新对齐歌词
- **下一步建议**：每轮回复结束后由一次独立的轻量请求生成最多 3 条可点击建议；生成失败或格式异常时静默跳过，不影响正文。建议只保留在当前会话内，刷新后不显示
- **批量提案**：对话中的多个生成提案可加入批次，一次性提交或整批取消
- **会话记忆**：从对话中提取语言、曲风、人声、能量/BPM、常用时长与避免项，可在对话面板查看与清空
- **用量统计**：设置页按时间范围汇总大模型调用与生成任务的 token/次数

密钥只发送到本机后端并保存在本地；读取接口仅返回“是否已配置”，不会回显明文。Windows 下写入后会用 `icacls` 将配置文件权限收紧为当前用户。

## 歌词对齐（可选）

1. 安装 Python 3.11，并在该解释器中安装 `torch`、`demucs`、`faster_whisper`
2. 将模型放到 `data/models`（开发态）；应用启动后“对齐环境”状态会显示是否就绪
3. 对齐解释器按以下顺序发现：`KARAOKE_ALIGNER_PYTHON` → 常见安装路径 → `python3.11` / `python` → `py -3.11` → Windows 注册表
4. 顶部滑杆可在 CUDA 与 CPU 之间切换；未检测到 CUDA 时 GPU 选项不可用

## 测试

```powershell
npm run test:backend
npm --prefix frontend test
npm run check
npm run test:electron
```

打包冒烟默认动态分配 CDP 与后端端口，不会与已安装版本冲突；可用环境变量覆盖：

```powershell
$env:KARAOKE_SMOKE_CDP_PORT = 9337
$env:KARAOKE_SMOKE_BACKEND_PORT = 8765
npm run smoke:packaged
```

## 打包说明

```powershell
npm run dist:win            # release/YuE2-Karaoke-Station-<version>-portable.exe
npm run dist:win:installer  # release/YuE2-Karaoke-Station-<version>-setup.exe
```

打包前会自动执行 `npm run prepare:engine`，把 `yue-server.exe` 与依赖 DLL 复制到 `build/yue2-engine` 并打进安装包。引擎构建产物默认取 `E:\comfyui\_yue2\engines\yue2\build\Release`，可用 `-Source` 或环境变量 `KARAOKE_YUE2_ENGINE_SOURCE` 覆盖。

仅生成解包目录（便于快速冒烟）：

```powershell
npm run build; npm run build:backend
npx electron-builder --win dir --x64 --publish never
```

- 国内网络下载 Electron 较慢时，可设置 `ELECTRON_MIRROR` 与 `ELECTRON_BUILDER_BINARIES_MIRROR`
- 当前未配置代码签名与自动更新，SmartScreen 可能提示未知发布者
- 便携版会把用户数据放到 exe 同级的 `YuE2KaraokeData`，复制目录即可整体迁移

## 环境变量

| 变量 | 用途 |
| --- | --- |
| `KARAOKE_DATA_DIR` | 覆盖数据目录（开发/测试隔离时使用） |
| `KARAOKE_BACKEND_EXTERNAL` | `1` 表示复用外部后端，不启动 sidecar |
| `KARAOKE_BACKEND_PORT` | 指定后端端口；打包模式默认自动选择空闲端口 |
| `KARAOKE_PYTHON` | 指定后端 Python 解释器 |
| `KARAOKE_ALIGNER_PYTHON` | 指定歌词对齐的 Python 3.11 解释器 |
| `KARAOKE_SMOKE` | `1` 跳过单实例锁（打包冒烟使用） |
| `KARAOKE_YUE2_ENGINE_DIR` | 本地引擎运行库目录（默认 `build/yue2-engine` 或安装包内 `resources/yue2-engine`） |
| `KARAOKE_YUE2_ENGINE_URL` | 本地引擎地址（默认 `http://127.0.0.1:8087`） |
| `KARAOKE_YUE2_MODEL_BASE` | 模型下载地址前缀；留空时先走 `hf-mirror.com` 再回落 Hugging Face |
| `PORTABLE_EXECUTABLE_DIR` | 由 portable 启动器注入，决定便携版数据目录 |

## 安全说明

- 后端只监听 `127.0.0.1`，CORS 仅允许本机任意端口与 `null` 来源
- 启动后通过 `/api/health` 的 `service=karaoke-backend` 校验，避免连到同端口的其他进程
- 所有密钥仅存于本机配置文件，不随打包产物分发

## 常见问题

- **界面提示“本机服务未连接”**：确认后端健康检查可访问；安装版会自动选择空闲端口，无需手动放行
- **出现 `Failed to fetch`**：通常为后端尚未就绪或已退出，界面会在服务恢复后自动重连
- **切换模型规格后开始下载、引擎重启**：新规格尚未下载时会先下载；切换后旧引擎空闲时会被停止，下一次生成本机任务自动加载新权重
- **本机生成提示显存不足**：本机模式要求 NVIDIA 显卡且显存 ≥ 8 GB；显存被其它程序占用时也会被拦截，可关闭占用程序后重试
- **下一步建议刷新后消失**：建议不落库，仅作为当前会话的交互提示
- **对齐环境未就绪**：检查 Python 3.11 与三个依赖是否安装在同一个解释器中
- **打包时目录重命名报 EPERM**：electron-builder 会回退为复制+删除，构建仍可成功；如持续失败可先关闭占用 `release/win-unpacked` 的进程

## 相关文档

- 贡献与开发约定：[CONTRIBUTING.md](CONTRIBUTING.md)
- 缺陷审计与分批修复记录：[.trae/specs/audit-codebase-health/audit-report.md](.trae/specs/audit-codebase-health/audit-report.md)
- 历史缺陷复盘：[BUGS.md](BUGS.md)

## 许可证

本仓库为私有项目，保留所有权利，详见 [LICENSE](LICENSE)。仓库内的第三方组件与模型遵循其各自许可证。
