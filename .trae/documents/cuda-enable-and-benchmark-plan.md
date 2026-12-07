# CUDA 后端启用与 CUDA/Vulkan 性能对比计划

## 1. 目标

按“目标 A”执行：

1. 编译带 CUDA 的 YuE2 引擎（CUDA + Vulkan + CPU，运行时动态选择），验证 `--device CUDA0` 真正生效
2. 不改业务代码，把引擎替换进项目，使默认生成走 CUDA
3. 通过应用真实任务，用同一首歌、同一参数分别跑 CUDA 与 Vulkan 各一次，对比速度

## 2. 现状分析（已核实）

| 项 | 现状 |
|---|---|
| 引擎源码 | `E:\comfyui\_yue2\engines\yue2`（yue2.cpp + ggml 子模块，源码完整） |
| 当前产物 | `build\Release` 只有 Vulkan 后端：`ggml-vulkan.dll`、`ggml-cpu.dll`，`ggml.dll` 静态导入 Vulkan |
| 项目使用目录 | `build/yue2-engine`（6 个文件：`yue-server.exe`、`ggml*.dll`、`LICENSE.txt`） |
| GPU | GTX 1070 8GB，驱动 577.00，Pascal 架构 = compute capability 6.1 |
| CUDA Toolkit | **未安装**（`nvcc` 缺失，`C:\Program Files\NVIDIA GPU Computing Toolkit` 为空） |
| 编译工具 | VS 18 BuildTools + `vcvars64.bat` 存在；CMake 4.3.2；VS 自带 ninja |
| 网络 | `developer.nvidia.com` 可访问（HTTP 200）；winget v1.29 可用 |
| 磁盘 | C 盘剩 21 GB，E 盘剩 2455 GB |
| 模型 | `data/models/yue2`：`YuE2-3B-Q8_0.gguf`（3.6 GB）、`YuE2-Vae-F32.gguf`（506 MB） |

关键代码事实：

- 上游 `CMakeLists.txt` 默认 CUDA 架构为 `75/80/86/89/120a/121a`，**不含 61**，GTX 1070 会报 “no kernel image”；必须显式传 `-DCMAKE_CUDA_ARCHITECTURES=61`
- 上游提供 `buildall.cmd`：`GGML_CPU_ALL_VARIANTS=ON + GGML_CUDA=ON + GGML_VULKAN=ON + GGML_BACKEND_DL=ON`，但它会删除整个 `build` 目录且不指定 CUDA 架构，不能直接使用
- `yue2_engine.py` 启动参数没有 `--device`，默认 “best available”；引擎支持 `--device CUDA0 / Vulkan0 / CPU`
- `yue2_engine.py` 支持 `KARAOKE_YUE2_ENGINE_URL` 连接外部引擎，可用于不改代码切换后端
- 引擎 API：`POST /synth`（返回 id）、`GET /job?id=`（状态）、`GET /job?id=&result=1`（音频）、`GET /health`

## 3. 已确认的决策

| 决策 | 选择 |
|---|---|
| CUDA 准备 | 用 winget 自动安装 CUDA Toolkit 12.8（Pascal 只能用 12.x，不能用 13） |
| 对比方式 | 应用真实任务：通过后端 API 提交两次，CUDA 一次、Vulkan 一次 |
| 是否改业务代码 | 不改；只替换引擎产物，Vulkan 对比用 `KARAOKE_YUE2_ENGINE_URL` 指向外部引擎 |

## 4. 实施步骤

### 阶段 1：安装 CUDA Toolkit 12.8

```powershell
winget search Nvidia.CUDA
winget install --id Nvidia.CUDA --version 12.8 --silent --accept-package-agreements --accept-source-agreements --disable-interactivity
```

- 需要管理员权限，沙箱外执行
- 若安装包包含驱动选项，取消勾选，保留现有 577 驱动
- 验证：`& "C:\Program Files\NVIDIA GPU Computing Toolkit\CUDA\v12.8\bin\nvcc.exe" --version`
- 失败兜底：从 NVIDIA 官方下载 `cuda_12.8.x_windows.exe`，用 `-s` 静默安装

### 阶段 2：备份现有 Vulkan 产物

```powershell
Copy-Item 'E:\comfyui\_yue2\engines\yue2\build\Release' 'E:\comfyui\_yue2\engines\yue2\build\Release.vulkan-backup' -Recurse
Copy-Item 'd:\资料\my-project\YuE2_Karaoke_Station\build\yue2-engine' 'd:\资料\my-project\YuE2_Karaoke_Station\build\yue2-engine.vulkan-backup' -Recurse
```

记录备份目录，作为回退点。

### 阶段 3：编译 all-backends 版本

在 `E:\comfyui\_yue2\engines\yue2` 执行（独立构建目录，不破坏现有 `build`）：

```cmd
call "C:\Program Files (x86)\Microsoft Visual Studio\18\BuildTools\VC\Auxiliary\Build\vcvars64.bat"
set PATH=C:\Program Files (x86)\Microsoft Visual Studio\18\BuildTools\Common7\IDE\CommonExtensions\Microsoft\CMake\Ninja;%PATH%
cd /d E:\comfyui\_yue2\engines\yue2
cmake -S . -B build-all -G "Ninja Multi-Config" -DGGML_CUDA=ON -DGGML_VULKAN=ON -DGGML_BACKEND_DL=ON -DGGML_CPU_ALL_VARIANTS=ON -DCMAKE_CUDA_ARCHITECTURES=61
cmake --build build-all --config Release -j %NUMBER_OF_PROCESSORS%
```

产物检查（`build-all\Release`）：

- 必须存在：`yue-server.exe`、`ggml.dll`、`ggml-base.dll`、`ggml-cuda.dll`、`ggml-vulkan.dll`、`ggml-cpu*.dll`
- 从 `C:\Program Files\NVIDIA GPU Computing Toolkit\CUDA\v12.8\bin` 复制缺失的运行库：`cudart64_12.dll`、`cublas64_12.dll`、`cublasLt64_12.dll`
- 用 PE 导入表确认 `ggml-cuda.dll` 依赖 `cublas64_12.dll`/`cudart64_12.dll`，`yue-server.exe` 不再静态依赖单一后端

### 阶段 4：验证 CUDA 真正启用

手动启动 CUDA 实例（模型目录含中文，按项目逻辑把工作目录切到模型目录、传纯文件名）：

```powershell
cd 'd:\资料\my-project\YuE2_Karaoke_Station\data\models\yue2'
& 'E:\comfyui\_yue2\engines\yue2\build-all\Release\yue-server.exe' --model YuE2-3B-Q8_0.gguf --vae YuE2-Vae-F32.gguf --host 127.0.0.1 --port 8091 --device CUDA0 --max-seq 12288
```

通过标准：

- `GET http://127.0.0.1:8091/health` 返回 200
- 启动日志出现 `[Load] ... backend: CUDA0`，且没有 “no kernel image is available” 报错
- 若失败：记录完整日志，停止并回退，不进入后续阶段

验证后停止该进程。

### 阶段 5：接入项目（零业务代码改动）

1. 用 all 版文件覆盖 `E:\comfyui\_yue2\engines\yue2\build\Release`（保留阶段 2 备份）
2. 复制同一批文件到项目 `build\yue2-engine`：`yue-server.exe`、`ggml.dll`、`ggml-base.dll`、`ggml-cuda.dll`、`ggml-vulkan.dll`、`ggml-cpu*.dll`、`cudart64_12.dll`、`cublas64_12.dll`、`cublasLt64_12.dll`、`LICENSE.txt`
3. 重启后端（不设 `YUE2_TEST_DURATION_SECONDS`）
4. 检查 `/api/generation/engine`：`installed=true`、`models_ready=true`
5. 生成一首短任务，确认 `data/logs/yue2-engine.log` 出现 `backend: CUDA0`

### 阶段 6：应用真实任务 A/B 对比

统一任务参数（两次完全相同，仅 title 后缀不同）：

```json
{
  "title": "后端对比-夜航",
  "style": "chinese pop, 90 bpm, warm female vocal, acoustic guitar, soft synth pad",
  "lyrics": "[Verse]\n路灯把影子拉得很长\n末班车驶过旧站台\n[Chorus]\n我沿着夜色慢慢走\n把没说完的话唱给风\n[Outro]\n唱给风",
  "duration_seconds": 60,
  "cot": "full",
  "steps": 32,
  "cfg": 3.0,
  "seed": 20261207,
  "request_id": "<每次唯一 uuid>"
}
```

**第一次（CUDA）**

1. 后端正常启动，不设 `KARAOKE_YUE2_ENGINE_URL`
2. `POST http://127.0.0.1:8765/api/generation/jobs` 提交任务
3. 轮询 `GET /api/generation/jobs/{id}` 到 `succeeded`
4. 记录：端到端耗时、`updated_at - created_at`、音频时长、`logs/yue2-engine.log` 中 `[Pipeline] Done ... (x realtime)` 行

**第二次（Vulkan）**

1. 停止后端与引擎进程
2. 手动启动 Vulkan 实例：
   `yue-server.exe ... --port 8092 --device Vulkan0 --max-seq 12288`
3. 以 `$env:KARAOKE_YUE2_ENGINE_URL='http://127.0.0.1:8092'` 重启后端
4. 提交同一任务（title 改为 `后端对比-夜航-vulkan`，其余参数相同）
5. 同上记录耗时与日志行
6. 对比完成后恢复：停止外部引擎，清空该环境变量重启后端

**对比输出**

| 指标 | CUDA0 | Vulkan0 |
|---|---|---|
| 端到端耗时 | 记录 | 记录 |
| 引擎内部耗时（Pipeline Done） | 记录 | 记录 |
| 实时倍率（x realtime） | 记录 | 记录 |
| 音频时长 | 记录 | 记录 |

### 阶段 7：收尾

- 保留 all 版引擎（后续打包可直接用 `prepare:engine` 从 `E:\...\build\Release` 复制）
- 汇总对比结果与日志证据
- 如需重打安装包，另行执行 `npm run dist:win:installer`
- 当前分支 `feat/gpu-backend-switch` 仅做产物替换，不产生业务代码改动；是否提交由用户决定

## 5. 风险与回退

| 风险 | 处理 |
|---|---|
| CUDA Toolkit 安装失败/下载慢 | 改用官方 exe 静默安装；已有 21 GB 空间 |
| CUDA 编译在 Pascal 上失败 | 回退 `Release.vulkan-backup`，报告具体编错误 |
| 启动报 no kernel image | 确认 `CMAKE_CUDA_ARCHITECTURES=61` 生效，重建 |
| CUDA 显存不足 | 8 GB 显存跑 Q8_0 约 4.4 GB + KV，理论上够；失败则记录并回退 |
| 编译时间较长 | 单架构 61 编译，使用全部核心并行 |
| 切换 Vulkan 后端口/进程残留 | 先确认 8091/8092/8765 无监听再启动 |

## 6. 验证清单

- [ ] `nvcc --version` 显示 12.x
- [ ] `build-all\Release` 存在 `ggml-cuda.dll`
- [ ] CUDA0 实例 `/health` 200，日志 `backend: CUDA0`，无 kernel image 错误
- [ ] 项目 `/api/generation/engine` 返回 installed / models_ready 为 true
- [ ] CUDA 任务 `succeeded`，日志含 `[Pipeline] Done`
- [ ] Vulkan 任务 `succeeded`，日志含 `[Pipeline] Done`
- [ ] 输出 CUDA vs Vulkan 耗时对比表
- [ ] 可回退到 `Release.vulkan-backup` / `yue2-engine.vulkan-backup`
