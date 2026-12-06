# YuE2 Karaoke Station

本机运行的音乐点歌台：通过云端 RunningHub 或本机 YuE2 引擎生成歌曲，自动对齐歌词，提供流畅播放与桌面歌词。

## 功能

- 助手对话生成歌曲：自然语言描述 → 参数校验 → 按设置提交云端 RunningHub 或本机 YuE2 → 自动下载/取回归档
- 双引擎手动切换：应用设置里选择云端或本机；本机模式首次使用自动下载约 4.4 GB 模型
- 歌词对齐：Demucs 分离人声 + Faster-Whisper 识别，生成 LRC；可在 CUDA / CPU 之间切换
- 曲库与播放器：导入 MP3/LRC、播放模式、均衡器、音量与进度恢复
- 桌面歌词：置顶穿透、拖动定位、字号/透明度/描边/颜色可调
- 历史对话：会话持久化、切换与删除
- 全程本机存储，密钥只保留在本机后端

## 技术栈

| 层 | 技术 |
| --- | --- |
| 桌面外壳 | Electron 45 + 单实例锁 + 动态端口 sidecar |
| 前端 | Svelte 5 + TypeScript + Vite 7 |
| 后端 | FastAPI + Uvicorn + Pydantic |
| 歌词对齐 | Python 3.11 + torch + Demucs + Faster-Whisper（可选组件） |
| 打包 | electron-builder（portable / NSIS） |

## 目录结构

```text
backend/        FastAPI 后端、任务与歌词对齐服务，backend/tests 为单元测试
frontend/       Svelte 前端与前端单测，frontend/dist 为构建产物
electron/       Electron 主进程、预加载脚本、桌面歌词与打包冒烟
aligner/        Python 3.11 歌词对齐 worker
scripts/        dev.ps1（开发环境）、web.ps1（网页版启动）
数据目录        开发态 ./data；安装版在 userData/data；便携版在 exe 同级 YuE2KaraokeData
```

## 环境要求

- Windows 10/11（主要目标平台，脚本为 PowerShell）
- Node.js >= 22.12、npm
- Python 3.14（后端与构建）；歌词对齐另需 Python 3.11 + `torch`、`demucs`、`faster_whisper`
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
| `npm run check` | svelte-check 类型检查 |
| `npm run test:backend` | 后端单元测试（unittest） |
| `npm --prefix frontend test` | 前端单元测试（node:test） |
| `npm run test:electron` | Electron 主进程单元测试 |
| `npm run smoke:electron` | 桌面歌词窗口冒烟 |
| `npm run dist:win` | 构建 portable 单文件版 |
| `npm run dist:win:installer` | 构建 NSIS 安装版 |
| `npm run smoke:packaged` | 对 `release/win-unpacked` 运行打包冒烟 |

## 服务配置

首次启动后在右上角进入“应用设置”，填写：

- 音乐生成引擎：云端 RunningHub 或本机 YuE2（手动切换）
- RunningHub：Workflow ID、API Key
- OpenAI 兼容大模型：Base URL、模型名、API Key

选择本机 YuE2 后会自动从 Hugging Face 下载模型到数据目录 `models/yue2`；设置页显示下载进度，失败可重试。模型下载完成前不能提交本地生成。安装包只包含引擎运行库（`yue2-engine`），不包含模型。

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
- **对齐环境未就绪**：检查 Python 3.11 与三个依赖是否安装在同一个解释器中
- **打包时目录重命名报 EPERM**：electron-builder 会回退为复制+删除，构建仍可成功；如持续失败可先关闭占用 `release/win-unpacked` 的进程

## 相关文档

- 缺陷审计与分批修复记录：[.trae/specs/audit-codebase-health/audit-report.md](.trae/specs/audit-codebase-health/audit-report.md)
- 历史缺陷复盘：[BUGS.md](BUGS.md)

## 许可证

本仓库尚未指定开源许可证（当前为私有项目）。如需对外发布，请补充 `LICENSE` 文件。
