# 贡献指南

本项目为 Windows 桌面应用（Electron + Svelte 前端 + FastAPI 后端），本地开发、测试与打包命令都依赖仓库根目录。

## 环境准备

```powershell
powershell -ExecutionPolicy Bypass -File scripts\dev.ps1
```

脚本会创建 `.venv`、安装后端与 npm 依赖，并同时启动后端（8765）、Vite（5173）与 Electron。运行时版本以 `.nvmrc`（Node）与 `.python-version`（后端 Python）为准；歌词对齐另需 Python 3.11 + `torch`、`demucs`、`faster_whisper`。

## 分支与提交

- 从 `main` 拉出功能分支：`feature/<简短主题>`；缺陷修复用 `fix/<简短主题>`
- 提交信息使用前缀：`feat`、`fix`、`refactor`、`test`、`docs`、`chore`
- 一个提交只做一件事；版本号顺延单独提交，例如：

```powershell
npm version 1.0.0-dev.17 --no-git-tag-version
git add package.json package-lock.json
git commit -m "chore: 版本号顺延至 1.0.0-dev.17"
```

## 提交前检查

```powershell
.venv\Scripts\python.exe -m unittest discover -s backend/tests
npm run check
npm --prefix frontend test
npm run test:electron
```

修改界面交互或 SSE 协议时，请同时在开发环境实际走一遍对应流程。

## 不要提交的文件

以下目录已在 `.gitignore` 中忽略，请勿强制添加：

- `data/`：本地会话、曲库、设置与模型权重（含密钥）
- `.venv/`、`node_modules/`、`frontend/dist/`、`backend-dist/`、`build/`、`release/`
- 任何 API Key、RunningHub Workflow ID、个人日志

## 打包

```powershell
npm run dist:win            # portable
npm run dist:win:installer  # NSIS 安装包
```

脚本会先执行 `npm run prepare:engine` 复制 `yue-server` 运行库，再构建前端与后端。运行库默认取 `E:\comfyui\_yue2\engines\yue2\build\Release`，可用 `-Source` 或 `KARAOKE_YUE2_ENGINE_SOURCE` 覆盖。模型权重不打进安装包，由用户在设置页按规格下载。
