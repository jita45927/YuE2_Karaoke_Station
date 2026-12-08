# 全量缺陷与安全审计报告（1.0.0-dev.3）

- 审计对象：`d:\资料\my-project\YuE2_Karaoke_Station`
- 审计分支：`audit/security-bug-review`（基于 `main` `466eafa`，版本 `1.0.0-dev.3`）
- 审计方式：只读静态审查 + 隔离环境动态复现 + 现有自动化测试 + 依赖扫描
- 审计约束：未修改业务代码，未调用 RunningHub/LLM 付费接口，未使用正式用户数据目录

## 1. 基线与环境

| 项目 | 值 |
| --- | --- |
| 操作系统 | Windows / PowerShell 5 |
| Node / Electron | v24.15.0 / 45.5.0 |
| Python | 3.14.5（`.venv`） |
| 后端测试 | 265 项通过 |
| 前端测试 | 78 项通过 |
| svelte-check | 0 errors / 0 warnings |
| Electron 测试 | 36 项通过 |
| 依赖扫描 | 根与 frontend `npm audit --omit=dev`：0 漏洞（生产） |

**动态验证环境**：`TestClient` 进程内隔离 + 临时数据目录（`%TEMP%\yue2-audit-*`），未启动正式实例、未触碰 `data/`。探测脚本位于 `%TEMP%\yue2-audit-probe.py`，输出见附录 A。

## 2. 严重度定义与统计

- **P0**：无法启动、崩溃、数据丢失/损坏、密钥泄露、核心流程完全不可用。
- **P1**：核心流程高概率失败或产生错误结果，或本地高危安全风险。
- **P2**：可感知缺陷、特定条件下异常、安全加固缺口，有绕行方式。
- **P3**：可维护性、测试缺口、日志噪音、纵深防御类低风险问题。

| 级别 | 数量 | 说明 |
| --- | --- | --- |
| P0 | 0 | 未发现启动即崩溃/密钥外泄的确定路径 |
| P1 | 4 | 1 项安全暴露面 + 3 项核心流程数据缺陷 |
| P2 | 16 | 安全加固 4、任务/引擎可靠性 4、导入与歌词 4、前端状态 4 |
| P3 | 17 | 见第 5 节汇总表 |

---

## 3. P1 缺陷

### P1-01 本地 API 完全无鉴权，且 CORS 放行 `Origin: null`

- **位置**：[backend/app/main.py](file:///d:/资料/my-project/YuE2_Karaoke_Station/backend/app/main.py#L156-L169)
- **复现（已实测）**：
  - `GET /api/settings` 带 `Origin: null` → `200`，响应头 `access-control-allow-origin: null`。
  - `OPTIONS /api/settings` 带 `Origin: null` → `200`，`allow-methods: GET, PUT, PATCH, POST, DELETE, OPTIONS`。
  - 无任何 token/Cookie/来源校验，所有 `/api/*` 匿名可调。
- **证据**：
  ```python
  application.add_middleware(
      CORSMiddleware,
      allow_origins=["null"],
      allow_origin_regex=r"^http://(127\.0\.0\.1|localhost):\d+$",
      allow_credentials=False,
      allow_methods=["GET", "PUT", "PATCH", "POST", "DELETE", "OPTIONS"],
      allow_headers=["Content-Type", "Range"],
  )
  ```
- **利用前提**：应用运行中 + 用户访问恶意网页（`<iframe sandbox>` 或本地 `.html` 可产生 `Origin: null`）。开发态端口固定 8765；打包态随机端口，需先探测。
- **影响**：恶意页面可读取曲库、全部 AI 会话（含歌词）、任务列表；可写设置、删除歌曲、触发付费生成。与 P2-10（LLM Base URL 可任意写）组合后可外泄 API Key。
- **根因**：为 `file://` 打包页面放行了不透明来源，但没有叠加任何身份校验。
- **修复方案**：
  1. `electron/main.cjs` 启动 sidecar 时用 `crypto.randomBytes(32).toString('hex')` 生成一次性 token，经 `KARAOKE_API_TOKEN` 传入；`preload.cjs` 通过 IPC 暴露给渲染进程。
  2. FastAPI 增加全局依赖 `require_token`：校验 `X-Karaoke-Token`，失败返回 401；`/api/health` 可豁免。
  3. 前端 `playerApi.ts` / `assistantApi.ts` / SSE 请求统一附带该头；`allow_headers` 增加 `X-Karaoke-Token`。
  4. 写接口补充 `Content-Type: application/json` 强制校验（与 P2-09 同批）。
- **不做**：不引入账号体系、不引入 OAuth，不做与本次无关的路由重构。
- **回归**：无 token 的所有请求 401；带 token 正常；刷新应用后旧 token 失效。

### P1-02 `jobs.json` 损坏或字段不兼容时后端直接无法启动

- **位置**：[job_service.py](file:///d:/资料/my-project/YuE2_Karaoke_Station/backend/app/job_service.py#L166-L174)、[main.py](file:///d:/资料/my-project/YuE2_Karaoke_Station/backend/app/main.py#L609)
- **复现（已实测）**：临时数据目录写入 `jobs.json = "{ broken json"`，构造 `GenerationJobService` → `json.JSONDecodeError`。因 `main.py:609` 在模块导入期执行 `app = create_app(auto_setup=True)`，整个进程启动失败，`/api/health` 也不存在。
- **证据**：
  ```python
  def _load_and_recover(self) -> None:
      if self.jobs_path.exists():
          data = json.loads(self.jobs_path.read_text(encoding="utf-8"))
          ...
          for record in records:
              job = GenerationJob.model_validate(record)
  ```
- **影响**：用户双击应用后无窗口、无提示；只能手工删除 `data/jobs.json`。触发场景：断电写坏、同步盘/杀软占用、旧版本字段不兼容、用户手工编辑。
- **根因**：设置存储有损坏隔离（`settings_store.py:139-150`），任务存储没有同等容错。
- **修复方案**：捕获 `(OSError, ValueError)`；将损坏文件重命名为 `jobs.json.corrupt-<时间戳>`；逐条 `model_validate`，单条失败跳过并记日志；成功解析的记录继续加载。
- **不做**：不改变任务 schema，不做跨版本迁移框架。
- **回归**：损坏文件、部分记录非法、字段未知三种用例均能启动并保留合法任务。

### P1-03 导入的 LRC 从不写入 manifest，歌词面板空白且重试对齐必然失败

- **位置**：[archive.py](file:///d:/资料/my-project/YuE2_Karaoke_Station/backend/app/archive.py#L279-L305)、[library.py](file:///d:/资料/my-project/YuE2_Karaoke_Station/backend/app/library.py#L289-L315)、[alignment_service.py](file:///d:/资料/my-project/YuE2_Karaoke_Station/backend/app/alignment_service.py#L175-L189)
- **复现（已实测）**：导入带 UTF-8 LRC 的歌曲后：
  - `manifest.json` 只有 `files: ['源文件.mp3.mp3', '源文件.mp3.lrc']`，**没有 `lyrics` 字段**；
  - `GET /api/songs/{id}/lyrics/state` 返回 `lines: []`；
  - 目录内没有 `lyrics.txt`，触发重新对齐时 `alignment_service` 读取 `lyrics.txt` 直接失败。
- **证据**：
  ```python
  lyrics_status = "ready"          # 只改状态
  # 未解析 LRC，未调用 record_lyrics，未写 lyrics.txt
  ...
  "lyrics_status": lyrics_status,
  # manifest 无 "lyrics" 键
  ```
- **影响**：导入歌曲歌词面板永久空白，无法手动对齐；点“重试歌词对齐”会把状态改成 failed（虽然 `.lrc` 仍在）。
- **根因**：导入链路只落盘 `.lrc` 文件，没有复用生成链路的 `record_lyrics()`。
- **修复方案**：`archive.import_audio` 中解码 LRC → `parse_lrc()` → 写 `manifest["lyrics"]`（status/lines/updated_at）→ 同时写 `lyrics.txt`；解码失败按 P2-06 的编码回退策略处理。
- **回归**：导入带/不带 LRC 两种路径；`/lyrics/state` 行数与 LRC 一致；重试对齐不再报 `FileNotFoundError`。

### P1-04 前后端歌词行索引不一致，手动调时/改词/删行会写到错误的行

- **位置**：[playerStore.ts](file:///d:/资料/my-project/YuE2_Karaoke_Station/frontend/src/lib/playerStore.ts#L306-L324)、[lrc.py](file:///d:/资料/my-project/YuE2_Karaoke_Station/backend/app/lrc.py#L68-L98)、[library.py](file:///d:/资料/my-project/YuE2_Karaoke_Station/backend/app/library.py#L395-L413)
- **复现**：准备含 `[00:10.00]`（空文本行）或 `[00:01.00][00:05.00]副歌`（多时间戳）的 LRC，在歌词面板调整某行时间/删除行。
- **证据**：
  - 前端：空文本行 `continue` 丢弃；多时间戳按每个 match 各 push 一行。
    ```ts
    const lineText = sourceLine.replace(timestampPattern, '').trim();
    if (!lineText) continue;
    for (const match of matches) { lines.push({...}); }
    ```
  - 后端：`_LRC_LINE = r"^\[(\d{1,3}):(\d{2}(?:\.\d{1,3})?)\](.*)$"` 只匹配第一个时间戳，正文包含后续时间戳；空文本行保留。
    ```python
    content = match.group(3).strip()
    lines.append({"start_seconds": ..., "text": content, ...})
    ```
  - 所有编辑接口仅按 `line_index` 写入：`lines[line_index]["start_seconds"] = ...`。
- **影响**：用户的编辑静默落到相邻/错误的行，反复操作会持续改写 `.lrc` 且界面不报错；属于用户数据被错误修改。
- **根因**：同一份 LRC 存在两套解析语义，且接口以不稳定的数组下标定位。
- **修复方案（二选一，推荐 A）**：
  - A（推荐）：后端 `parse_lrc` 与前端统一语义，并在 `LyricsState` 每行返回稳定 `id`（如 `时间戳+文本 hash` 或持久化 UUID），编辑接口改为按 `line_id` 定位；前端不再自行解析用于编辑。
  - B（最小改动）：前端解析严格对齐后端（保留空行、按首时间戳合并），并在编辑前校验行数与文本一致，不一致时强制重新拉取。
- **不做**：不改歌词文件格式，不引入数据库。
- **回归**：空文本行、多时间戳行、乱序行三组 LRC 的调时/改词/删行均命中目标行；非法索引返回 400 而非误改。

---

## 4. P2 缺陷

### 4.1 安全加固

#### P2-S1 无 CSRF 防护的“无 body”破坏性 POST 可被任意网页触发

- **位置**：[main.py](file:///d:/资料/my-project/YuE2_Karaoke_Station/backend/app/main.py#L252-L268)、`L309-L334`、`L383-L399`、`L401-L425`
- **复现（已实测）**：携带 `Origin: https://evil.example` 直接 `POST /api/songs/{id}/regenerate`，请求进入业务处理并返回业务 JSON（未做同源/来源校验）。同类端点：`purge-failed`（批量删歌）、`engine/release`、`models/download`、`alignment/setup/retry`、`songs/folder/open`、`songs/export`。
- **证据**：这些端点不接收 JSON body，浏览器按“简单请求”发送，不触发预检；服务端不校验 `Origin`/`Sec-Fetch-Site`。
- **影响**：静默删除失败任务对应歌曲、触发付费重新生成、拉起数 GB 模型下载、弹出文件夹/对话框。
- **修复**：所有状态变更端点强制 `Content-Type: application/json`（触发预检），并校验 `Sec-Fetch-Site in {same-origin, none}`；`file://` 页面会发送 `none`。与 P1-01 的 token 同批实施。
- **回归**：跨源简单 POST 返回 403/415；同源与 `file://` 正常。

#### P2-S2 音频导入无大小上限与流式保护

- **位置**：[main.py](file:///d:/资料/my-project/YuE2_Karaoke_Station/backend/app/main.py#L356-L376)
- **证据**：`audio_bytes = await audio.read()` 一次性读入内存；`library.import_song` 仅拒绝空文件与 `<64` 字节，无上限；`archive.mp3_duration` 再 `read_bytes()` 一次。
- **复现**：`POST /api/songs/import` 上传 1–2 GB multipart 文件 → 进程内存翻倍，最终 OOM 或写满磁盘。该请求为 `multipart/form-data`（CORS 安全列表），可在无预检情况下跨源发送。
- **影响**：后端崩溃或磁盘写满，影响曲库与任务日志。
- **修复**：读取 `Content-Length` 并拒绝 > 50MB（返回 413）；改为分块写入临时文件；`import_song` 增加 `max_bytes`；校验 MP3 帧头（`0xFF 0xEx`）。
- **回归**：50MB 内正常；超限 413 且不落盘；伪造 Content-Type 被拒。

#### P2-S3 LLM Base URL 无校验，可被改写为任意地址（SSRF / Key 外泄）

- **位置**：[settings_store.py](file:///d:/资料/my-project/YuE2_Karaoke_Station/backend/app/settings_store.py#L67-L70)、`L216-L223`；[assistant_llm.py](file:///d:/资料/my-project/YuE2_Karaoke_Station/backend/app/assistant_llm.py#L23-L29)
- **证据**：`base_url` 只做 `.strip()`，`chat_url()` 直接拼接 `/chat/completions`；请求头携带 `Authorization: Bearer {api_key}`；响应正文作为模型输出流回前端。
- **利用前提**：P1-01 或本机用户可写设置。
- **影响**：把 Key 发到攻击者服务器；指向 `http://127.0.0.1:<port>` 做本机 SSRF，并将响应作为“模型输出”回显。
- **修复**：`LlmSettings` 增加 `field_validator`：仅允许 `https://`（本机 `http://127.0.0.1|localhost` 白名单）；拒绝 userinfo；`chat_url()` 再做 `urlparse` 断言；保存前解析目标地址，拒绝公网域名解析到本机。
- **回归**：`file://`、`http://evil.com`、带 userinfo 的 URL 均 422。

#### P2-S4 API Key 明文落盘，仅依赖单文件 ACL

- **位置**：[settings_store.py](file:///d:/资料/my-project/YuE2_Karaoke_Station/backend/app/settings_store.py#L58-L70)、`L234-L257`
- **证据**：`api_key: str`，`json.dump(settings.model_dump())` 明文写 `settings.json`；`icacls` 失败只 `logger.warning`；便携版数据目录跟随 exe，FAT32/exFAT 无 ACL。
- **当前缓解（有效）**：`GET /api/settings` 只返回 `has_*_key` 布尔；`.gitignore` 已忽略 `data/`；NTFS 下 ACL 已收紧到当前用户。
- **影响**：同机其他账户、备份、便携包复制即可直接盗用额度与账单。
- **修复**：Windows 下用 DPAPI（`safeStorage` 或 `CryptProtectData`）加密两个 key 字段后再落盘，读取时解密；`icacls` 失败在设置界面显式告警；便携版启动检测非 NTFS 并提示。
- **回归**：`settings.json` 中不再出现明文 key；旧文件可迁移读取。

### 4.2 任务与引擎可靠性

#### P2-J1 取消与“已完成归档”竞态会把 `succeeded` 覆盖为 `cancelled`

- **位置**：[job_service.py](file:///d:/资料/my-project/YuE2_Karaoke_Station/backend/app/job_service.py#L429-L453)、`L781-L789`
- **证据**：`cancel()` 在网络调用后用 `expected=None` 无条件写 `cancelled`；worker 完成时用 `expected="running"` 写 `succeeded`。中间窗口内取消会覆盖成功状态。
- **影响**：云端已扣费且音频已落盘，歌曲却显示“已取消/失败”、无法播放，用户可能再次付费。
- **修复**：`cancel()` 写终态改用 `expected="running"`；若已进入终态则返回 409 并保留成功状态；已归档时提示“已生成完成，取消无效”。
- **回归**：模拟 cancel 与 archive 并发，最终必须为 `succeeded`。

#### P2-J2 任务无总体超时，云端永久 RUNNING 或本地引擎假死时永久“生成中”

- **位置**：[job_service.py](file:///d:/资料/my-project/YuE2_Karaoke_Station/backend/app/job_service.py#L37)、`L820-L838`、`L867-L873`
- **证据**：`MAX_QUERY_RETRIES=90` 只统计“查询抛异常”；查询成功但状态非终态时无限轮询；本地只要 `status()` 不返回终态就无限更新进度。
- **影响**：任务永久卡住，本地引擎无法按显存策略释放，用户只能手动取消。
- **修复**：为 `running` 增加最大时长（云端建议 30 分钟、本地按目标时长 × 2 + 5 分钟）；记录最后状态变化时间，超时标记 `failed` 并给出可操作提示。
- **回归**：永远返回 RUNNING 的 FakeClient 在阈值后进入 failed；正常任务不受影响。

#### P2-J3 `_set_status` 落盘失败不回滚内存，任务永久卡在 `submitting`

- **位置**：[job_service.py](file:///d:/资料/my-project/YuE2_Karaoke_Station/backend/app/job_service.py#L398-L427)、`L561-L568`
- **证据**：先 `setattr` 修改内存，再 `_save_locked()`；保存抛错不回滚。`_next_job()` 只调度 `running/queued`，`submitting` 永不回收；`cancel()` 拒绝 `submitting`。
- **触发**：`jobs.json` 被占用、磁盘满、权限异常。
- **影响**：任务永久“正在提交”，重启前无法取消。
- **修复**：改为“构造副本 → 保存成功 → 替换内存”；`_next_job()` 对超时的 `submitting` 回收为 `unknown/failed`。
- **回归**：注入一次保存失败，后续 `run_once` 能恢复。

#### P2-J4 本地引擎 `_process` 残留会让 `is_available()` 永久 False，并遗留孤儿进程

- **位置**：[yue2_engine.py](file:///d:/资料/my-project/YuE2_Karaoke_Station/backend/app/yue2_engine.py#L488-L497)、`L550-L570`；[job_service.py](file:///d:/资料/my-project/YuE2_Karaoke_Station/backend/app/job_service.py#L696-L707)
- **证据**：`is_available()` 发现 `_process.poll() is not None` 直接返回 False，不探测端口、不清引用；`_spawn()` 覆盖 `_process`/`_log_handle` 前不关闭旧实例。
- **触发**：首次加载模型超过 240s；引擎被杀后重试；提交失败后立即重试。
- **影响**：本次应用生命周期内本地生成彻底不可用；旧引擎继续占用显存/端口。
- **修复**：`poll()` 非空时置空 `_process` 并重试端口探测；`_spawn()` 前 `close()` 旧进程与日志句柄；`_submit_local` 失败分支按需关闭引擎。
- **回归**：真实引擎 start/close/重复 start 测试（当前仅 Fake）。

### 4.3 导入与歌词

#### P2-I1 导入接口 `title` 绑定错误，且文件名出现双重扩展名

- **位置**：[main.py](file:///d:/资料/my-project/YuE2_Karaoke_Station/backend/app/main.py#L356-L376)、[archive.py](file:///d:/资料/my-project/YuE2_Karaoke_Station/backend/app/archive.py#L265)、[playerApi.ts](file:///d:/资料/my-project/YuE2_Karaoke_Station/frontend/src/lib/playerApi.ts#L143)
- **复现（已实测）**：表单传 `title=自定义歌名`、音频名 `源文件.mp3` → 返回 `title=源文件.mp3`，磁盘文件 `源文件.mp3.mp3`，LRC `源文件.mp3.lrc`。
- **证据**：后端 `title: str = ""` 被 FastAPI 当作 query 参数；前端 `form.append('title', ...)`。`master_name = f"{file_stem(title)}.mp3"` 而 `file_stem` 不剥离扩展名。
- **影响**：每次导入的歌名都错误，助手按用户歌名检索失败。
- **修复**：改为 `title: str = Form("")`；入库前 `Path(title).stem` 再 `file_stem()`。
- **回归**：自定义标题、无标题、带点号标题三组。

#### P2-I2 GBK/BOM LRC 导致编辑接口 500、解析失败

- **位置**：[library.py](file:///d:/资料/my-project/YuE2_Karaoke_Station/backend/app/library.py#L340-L344)、[archive.py](file:///d:/资料/my-project/YuE2_Karaoke_Station/backend/app/archive.py#L280-L291)
- **复现（已实测）**：导入 GBK 编码 LRC 后 `PATCH /api/songs/{id}/lyrics/timing` → `500 Internal Server Error`。
- **证据**：`read_text(encoding="utf-8")` 在 `try` 之外，`UnicodeDecodeError` 直接冒泡。
- **影响**：国内常见 GBK 歌词无法编辑/对齐；BOM 文件首行无法匹配。
- **修复**：读取改用 `utf-8-sig`，失败回退 `gb18030`；导入时统一转码为 UTF-8；解析前剥离 BOM。
- **回归**：UTF-8、UTF-8 BOM、GBK 三种 LRC 均可读写。

#### P2-I3 删除歌曲与正在运行的对齐子进程竞态：删除被吞、歌曲“复活”

- **位置**：[library.py](file:///d:/资料/my-project/YuE2_Karaoke_Station/backend/app/library.py#L480-L492)、[archive.py](file:///d:/资料/my-project/YuE2_Karaoke_Station/backend/app/archive.py#L228-L250)、[library.py](file:///d:/资料/my-project/YuE2_Karaoke_Station/backend/app/library.py#L185-L196)
- **证据**：删除只取消生成任务，不从对齐队列移除、不终止 worker；`unlink()` 失败被 `except OSError: pass` 吞掉；`list()` 会重新收录仍有合法 manifest 的目录；对齐结束还会写回 LRC/manifest。
- **影响**：用户删除后歌曲再次出现，或留下无法清理的孤儿文件；并发编辑可能 500。
- **修复**：删除时按 `song_id` 取消对齐任务并终止子进程；`remove()` 失败向上返回；`list()` 增加“删除中”墓碑。
- **回归**：对齐进行中删除，最终目录消失且列表不再出现。

#### P2-I4 对齐完成会覆盖用户刚保存的手动歌词编辑

- **位置**：[library.py](file:///d:/资料/my-project/YuE2_Karaoke_Station/backend/app/library.py#L49)、`L347-L377`；[alignment_service.py](file:///d:/资料/my-project/YuE2_Karaoke_Station/backend/app/alignment_service.py#L294-L332)
- **证据**：`_lrc_lock` 只保护 API 编辑；对齐 worker 与助手 `update_song_lrc` 直接 `atomic_write_text` + `record_lyrics()`，不共享锁。
- **影响**：对齐完成会把整份 LRC 覆盖为识别结果，用户手动修正静默丢失。
- **修复**：把锁提升为 `MusicArchive` 级共享锁（对齐、API、助手统一获取）；`record_lyrics` 内部加锁并做版本号 CAS。
- **回归**：对齐与编辑并发，后完成者不能覆盖已有更新的编辑。

### 4.4 前端状态

#### P2-F1 曲库 3 秒硬超时 + 3 秒轮询：慢响应时永久空曲库且无错误

- **位置**：[playerStore.ts](file:///d:/资料/my-project/YuE2_Karaoke_Station/frontend/src/lib/playerStore.ts#L233-L263)、`L300-L303`
- **证据**：`setTimeout(() => controller.abort(), 3000)`；`AbortError` 被静默吞掉并返回旧值、不写 `libraryError`；轮询间隔同为 3000ms；手动刷新复用同一个在途 Promise。
- **影响**：曲库较大或首次预热超过 3s 时，界面永久显示空态，无错误、无重试提示。
- **修复**：区分“超时”与“用户取消”，超时写错误并退避重试；请求超时应大于轮询间隔（如 10s）；手动刷新绕过背景请求并反馈。
- **回归**：mock 5s 延迟，UI 显示错误并可恢复；正常路径不回归。

#### P2-F2 流式回复中清空/删除会话，ChatPanel 停在已删除的“幽灵会话”

- **位置**：[ChatPanel.svelte](file:///d:/资料/my-project/YuE2_Karaoke_Station/frontend/src/lib/ChatPanel.svelte#L402-L416)、[HistoryPanel.svelte](file:///d:/资料/my-project/YuE2_Karaoke_Station/frontend/src/lib/HistoryPanel.svelte#L57-L85)
- **证据**：清空逻辑包在 `if (!busy)` 内，但 `_lastSyncId` 已先置 `null`，后续响应式块不再触发；`send()` 结束时仍会把已删除 id 回写父级。
- **影响**：界面展示历史列表中不存在的会话，再发消息报“会话不存在”，必须手动新建对话。
- **修复**：外部清空/删除时先 `cancelActiveStream()` 再无条件下重置；`_lastSyncId` 仅在处理完成后更新；`send()` 提交返回 id 前校验会话仍存在。
- **回归**：流式中清空/删除，结束后状态为空且可正常新发。

#### P2-F3 歌词时间防抖保存与删除/插入行竞态，失败会丢弃整批改动

- **位置**：[LyricsPanel.svelte](file:///d:/资料/my-project/YuE2_Karaoke_Station/frontend/src/lib/LyricsPanel.svelte#L160-L174)、`L253-L285`、`L382-L401`
- **证据**：调时 250ms 防抖按 `index` 排队；删除/插入立即请求导致行号位移；批量 `flushSaves` 中一条失败即中断，`pendingSaves.clear()` 丢弃剩余改动。
- **影响**：时间调整写到相邻行或整批丢失，只显示一行小字错误，刷新后“改了又变回去”。
- **修复**：删除/插入前 `await flushSaves()` 并清定时器；编辑改按行 id 定位；失败保留队列并逐项重试/回滚显示。
- **回归**：调时后立刻删除首行、批量保存中一条失败，均不写错行、不丢改动。

#### P2-F4 助手生成提案剥离 `request_id`，重复提交会重复扣费

- **位置**：[assistant_tools.py](file:///d:/资料/my-project/YuE2_Karaoke_Station/backend/app/assistant_tools.py#L887)、`L906`；[assistant_service.py](file:///d:/资料/my-project/YuE2_Karaoke_Station/backend/app/assistant_service.py#L559-L580)
- **证据**：`payload.setdefault("request_id", ctx.generation_request_id)` 后 `body.model_dump(exclude={"request_id"})` 将幂等键删除；`submit_generation_proposal` 重建请求时不补回。`jobs.create()` 的唯一幂等依据是 `request_id`。
- **影响**：响应丢失后重试、刷新后再点、双窗口同点，都会创建两个付费任务。
- **修复**：提案保留 `request_id` 并原样传给 `jobs.create`；服务端对 `conversation_id + tool_call_id` 做幂等短路。
- **回归**：连续两次提交同一提案只产生一个任务。

### 4.5 Electron 与启动

#### P2-E1 生产环境仍信任 `ELECTRON_RENDERER_URL` / `KARAOKE_SMOKE`

- **位置**：[main.cjs](file:///d:/资料/my-project/YuE2_Karaoke_Station/electron/main.cjs#L39)、`L227`、`L256-L259`、`L267-L269`
- **证据**：`const rendererUrl = process.env.ELECTRON_RENDERER_URL;` 无 `app.isPackaged` 判断；存在该变量时 `devTools: true`、加载远程 URL、`will-navigate` 白名单变为该地址；`KARAOKE_SMOKE=1` 可关闭单实例锁。
- **影响**：受控环境变量启动时，远程页面获得 `window.karaoke`（桌面歌词控制、运行时信息），可做视觉钓鱼；双实例共享便携数据目录并发写。
- **修复**：仅 `!app.isPackaged` 时读取这两个变量；若保留，校验 URL host 必须为 `127.0.0.1|localhost`。
- **回归**：打包产物忽略该变量；开发态正常。

#### P2-E2 sidecar 退出无监控，bootstrap 无兜底，失败时 splash 可能永久置顶

- **位置**：[main.cjs](file:///d:/资料/my-project/YuE2_Karaoke_Station/electron/main.cjs#L107-L110)、`L280`、`L326-L344`
- **证据**：`child.on('exit', () => { if (sidecar === child) sidecar = null; })` 不记录退出码、不通知渲染层、不重启；`app.whenReady().then(bootstrap)` 无 `.catch`；兜底定时器在 `createSplash()` 之后注册。
- **影响**：后端崩溃后界面仍“在线”但所有请求失败；启动早期抛错时欢迎页可能永久置顶无法关闭。
- **修复**：exit 记录 code/signal、通知渲染层“服务已断开”、有限次退避重启；`bootstrap().catch(failStartup)`；定时器提前注册。
- **回归**：强杀 sidecar → 界面出现断开提示并可重启；bootstrap 抛错 → 显示错误框后退出。

#### P2-E3 开发态固定 8765 且健康检查可伪造，可能连到孤儿/旧版后端

- **位置**：[main.cjs](file:///d:/资料/my-project/YuE2_Karaoke_Station/electron/main.cjs#L114-L121)、`L269`；[backendRuntime.cjs](file:///d:/资料/my-project/YuE2_Karaoke_Station/electron/backendRuntime.cjs#L6-L13)
- **证据**：开发态直接返回 `'8765'`；健康检查只校验 `status==='ok' && service==='karaoke-backend'`（字符串公开可伪造）；开发态豁免单实例锁。
- **影响**：两个实例静默共用后端与数据目录；设置（含 API Key）写入非预期实例；界面显示在线但行为与代码不一致。
- **修复**：健康响应加入主进程生成的启动 nonce 与 `version`/`data_dir` 校验；开发态也用 `findFreePort()`；`KARAOKE_BACKEND_PORT` 做 1–65535 校验。
- **回归**：预占 8765 启动 → 不再误判就绪；双开 → 第二实例聚焦已有窗口。

---

## 5. P3 汇总（低风险 / 纵深防御 / 测试缺口）

| 编号 | 位置 | 问题 | 修复方向 |
| --- | --- | --- | --- |
| P3-01 | `job_service.py:976,983`；`runninghub_client.py:193` | 任务日志含本地绝对路径与第三方响应体前 500 字符，未脱敏 | 复用 `alignment_setup._sanitize` 的正则 |
| P3-02 | `yue2_engine.py:190-201`；`align_worker.py:190-196` | 模型仅校验长度/魔数/8 位 SHA 前缀；`HF_ENDPOINT` 可被环境变量覆盖 | 补全 SHA256、整文件校验、环境变量白名单 |
| P3-03 | `library.py:340`；`archive.py:280` | （并入 P2-I2）LRC 编码处理缺失 | 同 P2-I2 |
| P3-04 | `assistant_tools.py:1071-1093` | `cancel_generation` 无歌名参数，默认取消“最新活动任务” | schema 增加 `song`，多匹配时要求确认 |
| P3-05 | `HistoryPanel.svelte:22-55,176` | 过期刷新会“复活”已删会话；双击新对话重复创建 | 删除后使在途刷新令牌失效；新对话加在途锁 |
| P3-06 | `playerStore.ts:430-473,543-548` | `selectionInFlight` 在切歌途中被暂停后永久为 true | 暂停/停止时复位，或改用请求令牌判定 |
| P3-07 | `ChatPanel.svelte:108-139` | 旧任务刷新 Promise 的 `finally` 无条件清空新指针，导致新请求被中止 | `finally` 内判等后清空 |
| P3-08 | `ServiceSettingsDialog.svelte:52-71,150-161,465-475` | 设置读取无超时；读取失败后只读 Workflow ID 挡住保存 | 加超时与错误态；按引擎条件校验 |
| P3-09 | `JobLogPanel.svelte:28-55` | 日志轮询无超时、无 abort，一次挂起永久停更 | 加 5s 超时与 `onDestroy` abort |
| P3-10 | `LyricsPanel.svelte:93-98,195-221` | 双击时间后直接回车会按 0.1s 精度截断写回 | 编辑初值用原精度，值未变不提交 |
| P3-11 | `App.svelte:178-182`；`desktopLyrics.ts:54-61` | 桌面歌词 80ms 同步无条件运行（无窗口/网页版也跑） | 仅在窗口可见或存在 bridge 时启动 |
| P3-12 | `ServiceSettingsDialog.svelte:346-349` | `percent` 直接拼入 `style` 宽度（理论样式注入） | `Number()` + `Math.min/max` 夹取 |
| P3-13 | `electron/main.cjs:211-229`；`desktopLyrics.cjs:175-182` | 未设置 `setPermissionRequestHandler`，权限默认放行 | 显式 `callback(false)`，按需白名单 |
| P3-14 | `electron/main.cjs:187-193`；`splash.html` | splash 关闭 sandbox、无 CSP、无导航拦截 | `sandbox: true` + CSP + 导航全拦 |
| P3-15 | `electron/main.cjs:243-248` | `shell.openExternal` 对任意 http(s) 直接外开 | 域名白名单或二次确认 |
| P3-16 | `electron/main.cjs:292-309` | `app:*`/`splash:*` 通道未校验 sender | 抽公共 `assertSender` |
| P3-17 | `scripts/prepare-yue2-engine.ps1:51-101` | 引擎准备无哈希/签名校验，硬编码本机路径，`Remove-Item -Recurse -Force` | 固定 SHA256 清单、移除硬编码、校验目标在仓库内 |
| P3-18 | `package.json:60-68` | 发布物未签名、无 SHA256SUMS；对齐依赖用户自装 Python 3.11 | 代码签名或发布校验文件；打包运行时或启动检测提示 |
| P3-19 | `main.py:378-381,244-250` | `GET /api/songs/folder` 返回完整绝对路径；引擎接口返回显卡型号/显存 | 返回相对路径/布尔能力 |
| P3-20 | `LibraryList.svelte:183-185` | 导入失败未清空 input，无法重试同一文件 | 失败分支同样清空 |
| P3-21 | `alignmentSetupStore.ts:12-47` | 退订/重订竞态可能产生两条轮询链 | `finally` 中判断 `active` 与定时器归属 |

> P3 表中与安全相关的条目（P3-02、P3-13~16）均需要“渲染层已有代码执行能力”或“本机写权限”作为前提，当前不具备远程直接利用路径，因此按纵深防御处理；P3-01、P3-19 属信息暴露，影响面限于本机已登录用户。

**已确认为“未发现问题”的检查项**：

- 路径遍历 / zip slip：`song_id` 有正则约束，`song_dir()` 做 `resolve()` + 父目录比对；全仓库无 zip/tar 解压代码。
- 命令注入：全部子进程为列表参数，无 `shell=True`/`os.system`；PowerShell 使用静态脚本文本。
- XSS：全仓库无 `{@html}`/`innerHTML`/`eval`/`new Function`；歌词、歌名、LLM 输出均走 Svelte 文本插值；页面有 CSP。
- 密钥泄漏：`GET /api/settings` 仅返回布尔；`.gitignore` 覆盖 `data/`、`.env`；仓库无真实密钥。
- Electron 窗口基线：主窗/歌词窗 `contextIsolation: true`、`sandbox: true`、`nodeIntegration: false`；桌面歌词 IPC 有发送者与参数校验。
- 依赖：生产依赖 npm audit 0 漏洞；Electron 45.5.0 为当前主版本线。

---

## 6. 分批修复方案

**所有条目的统一约束**：只改条目列出的文件与函数，不顺带重构、不调整接口契约之外的字段；每项独立提交，可按单文件回滚；回归范围以第 4 节各条的“回归”与第 7 节用例为准。P3 批次仅做最小改动，不引入新抽象。

### 批次 A（P1，优先，建议一次发版内完成）

| 项 | 改动文件 | 验收标准 | 风险 / 回滚 |
| --- | --- | --- | --- |
| A1 API token + 写接口 JSON 校验 | `electron/main.cjs`、`preload.cjs`、`backend/app/main.py`、`frontend/src/lib/playerApi.ts`、`assistantApi.ts` | 无 token 全部 401；跨源简单 POST 403；应用内功能无回归 | 中：涉及全部请求；按“先兼容（token 可选）→ 强制”两阶段上线，出问题关闭强制开关 |
| A2 jobs.json 容错 | `backend/app/job_service.py` | 损坏/部分非法记录可启动并保留合法任务 | 低：仅新增异常分支 |
| A3 导入 LRC 入库 | `backend/app/archive.py`、`library.py` | 导入后 `lyrics/state` 行数正确；重试对齐成功 | 低：仅导入路径 |
| A4 歌词行索引统一 | `backend/app/lrc.py`、`models.py`、`library.py`、`frontend/src/lib/playerStore.ts`、`LyricsPanel.svelte` | 三类特殊 LRC 编辑均命中目标行 | 中：接口字段变化；先加 `line_id` 可选，前端逐步切换 |

**依赖**：A1 与 A2/A3/A4 可并行；A1 的“强制阶段”应在杀毒软件/代理环境回归后再开启。

**不做**：不改数据库、不重构任务状态机、不引入前端框架迁移。

### 批次 B（P2 安全，紧随 A）

- B1（P2-S1 + P2-S2 同批）：统一请求体大小限制 + 强制 JSON Content-Type + 流式落盘。
- B2（P2-S3）：LLM Base URL 校验。
- B3（P2-S4）：DPAPI 加密 Key + ACL 失败告警。

**验收**：7.5 节 1–5 项安全脚本全部符合预期；`settings.json` 无明文 key；正常导入/设置/生成不受影响。

### 批次 C（P2 任务/引擎/文件，可靠性专项）

- C1：`cancel`/完成竞态 + 总超时。
- C2：`_set_status` 失败回滚 + `submitting` 回收。
- C3：本地引擎残留进程清理。
- C4：删除与对齐队列/子进程协调。
- C5：LRC 共享锁 + 版本号 CAS。
- C6：导入编码统一（P2-I2）与导入标题（P2-I1）。

**验收**：7.2 节对应后端用例全绿；并发场景无 `succeeded` 被覆盖、无永久 `submitting`、删除后不复活。

### 批次 D（P2 前端/Electron）

- D1：playerStore 超时与错误可见。
- D2：会话清空/删除与流式竞态。
- D3：歌词防抖与删/插行串行化。
- D4：提案 `request_id` 幂等。
- D5：Electron 环境变量、sidecar 监控、健康 nonce。

**验收**：7.3、7.4 节用例全绿；7.7 手工清单 1–6 项通过。

### 批次 E（P3，按迭代吸收）

按第 5 节表格逐项处理，优先 P3-01（日志脱敏）、P3-02（模型校验）、P3-07/09/10（前端卡顿/精度）、P3-13~16（Electron 纵深防御）。

**验收**：单条修复有对应用例或手工验证记录；不得引入新的 P1/P2。

---

## 7. 测试验证方案

### 7.1 基线命令（每次修复后必跑）

```powershell
.venv\Scripts\python.exe -m unittest discover -s backend/tests -p "test_*.py"
npm --prefix frontend test
npm run check
npm run test:electron
```

通过标准：全绿，且不新增警告；任何新增失败必须修复后才能进入下一批。

### 7.2 新增后端回归用例

| 用例 | 断言 |
| --- | --- |
| `jobs.json` 损坏/部分非法/字段未知 | 服务可构造；合法任务保留；坏文件被隔离为 `.corrupt-*` |
| `cancel` 与 `succeeded` 并发 | 最终状态必须为 `succeeded`；返回 409 而非覆盖 |
| 永远 RUNNING 的 FakeClient | 超过阈值进入 `failed`，日志含超时原因 |
| `_save_locked` 抛 `OSError` 后 `run_once` | 任务可恢复，不再永久 `submitting` |
| `/api/songs/import` 契约 | 自定义 title 生效；文件名无 `.mp3.mp3`；`lyrics/state` 行数正确 |
| GBK / UTF-8 BOM LRC | 编辑接口 200；内容正确 |
| 对齐中删除歌曲 | 目录删除后 `list()` 不再出现；无异常 500 |
| 同一提案提交两次 | 仅创建一个任务（`request_id` 幂等） |
| 无 token 请求 | 401；跨源 bodyless POST 403 |

### 7.3 新增前端用例

- `playerStore`：mock 5s 延迟 → 显示错误、可恢复；3s 内正常。
- `ChatPanel`：流式中清空/删除 → 状态清空、无幽灵会话；旧刷新 Promise 不清空新指针。
- `LyricsPanel`：调时后立刻删首行 → 无错位；批量保存一条失败 → 其余改动保留。
- `HistoryPanel`：删除后过期刷新到达 → 已删项不复活。

### 7.4 新增 Electron 用例

- 打包态忽略 `ELECTRON_RENDERER_URL` / `KARAOKE_SMOKE`。
- sidecar 强杀 → 触发断开事件与有限重启。
- 健康检查 nonce/version 不匹配 → 不判定就绪。
- `app:*`/`splash:*` 通道拒绝非白名单 sender。

### 7.5 安全验证（手工 + 脚本）

```powershell
# 1) 无 token 访问应 401（启动隔离实例）
Invoke-WebRequest http://127.0.0.1:8775/api/settings -SkipHttpErrorCheck

# 2) 伪造 Origin 的简单 POST 应 403
Invoke-WebRequest -Method POST http://127.0.0.1:8775/api/generation/jobs/purge-failed `
  -Headers @{ Origin = 'https://evil.example' } -SkipHttpErrorCheck

# 3) 超大上传应 413（构造 60MB 临时文件，指向临时数据目录）
# 4) 设置 Base URL 为 file:/// 或 http://evil.example 应 422
# 5) 保存 Key 后检查 data/settings.json 不含明文
Select-String -Path $env:TEMP\yue2-audit-data\settings.json -Pattern 'sk-','api_key'
```

### 7.6 隔离运行冒烟（不污染正式数据）

```powershell
$env:KARAOKE_DATA_DIR = "$env:TEMP\yue2-audit-data"
$env:KARAOKE_BACKEND_PORT = "8775"
.venv\Scripts\python.exe -m uvicorn app.main:app --app-dir backend --port 8775
# 前端：Vite 5175，代理指向 8775
```

通过标准：冷启动无 500、无控制台未处理异常；曲库/历史/设置/播放主路径可用；不触发付费生成。

### 7.7 手工核对清单（按用户偏好，人工目视）

1. 导入带中文 LRC 的 MP3：歌名正确、无双重扩展名、歌词面板有内容。
2. 多时间戳/空行 LRC：调时、改词、删行均命中目标行。
3. 对齐进行中删除歌曲：列表不再出现、无错误弹窗。
4. 助手回复中清空会话：无幽灵会话，可继续新建并发送。
5. 设置读取失败/后端断开：界面有明确错误，不永久卡“加载中”。
6. 桌面歌词隐藏时 CPU 占用不随 80ms 同步持续升高。

### 7.8 失败处理

- 任一批次新增失败：回滚该批次改动（按文件级 `git revert`），保留报告，重新评估根因。
- 安全项验证失败：按 P1 处理，禁止带病发版。
- 浏览器/Electron 自动化不稳定时，按用户偏好改用手工清单核对，不反复调试自动化连接。

---

## 附录 A：隔离动态验证输出

```
== CHECK 1: 损坏的 jobs.json 是否阻断启动 ==
  RESULT: JSONDecodeError: Expecting property name enclosed in double quotes: line 1 column 3 (char 2)
== CHECK 2: 导入接口 title 绑定 / 文件名 / 歌词入库 ==
  HTTP: 200
  title: 源文件.mp3
  lyrics_status: ready | lyrics_url: /api/songs/.../lyrics
  files: ['源文件.mp3.mp3', '源文件.mp3.lrc']
  manifest 含 lyrics 字段: False
  /lyrics/state 行数: 0
== CHECK 3: GBK 编码 LRC 编辑 ==
  HTTP: 500 | body: Internal Server Error
== CHECK 4: CORS 行为 ==
  Origin null GET: 200 | ACAO: null
  Origin evil GET: 200 | ACAO: None
  Origin null preflight: 200 | ACAO: null
  allow-methods: GET, PUT, PATCH, POST, DELETE, OPTIONS
== CHECK 5: 无 body 破坏性 POST 是否被跨源拒绝 ==
  regenerate from evil origin: 404 | body: {"detail":"这首歌没有可重用的生成参数（例如导入歌曲），无法重新生成"}
  （说明：请求已进入业务处理并返回业务响应，未在跨源层被拒绝）
```

**审计局限与已核查事项**：

- 探测脚本导入 `app.main` 时会以默认数据目录构造一个生产 `app` 实例，这是本次验证方式的一个副作用。事后已核查：`data/jobs.json` 中不存在探测用的歌曲（`源文件`、`gbk歌`、`自定义歌名`），`data/music` 最新目录为本机真实生成任务（`Sunlight On My Shoes`，provider=local），探测导入全部落在 `%TEMP%` 临时目录。后续若要重复执行，应在导入前设置 `KARAOKE_DATA_DIR` 指向临时目录。
- 未重复执行浏览器自动化运行时审计（按用户偏好改用手工清单），前端侧结论来自静态审查 + 78 项既有测试；浏览器相关核对项列入 7.7。
- `npm audit` 只覆盖 npm 注册表公告，Electron 自身 CVE 需对照官方安全公告；打包产物的原生 DLL 运行时行为未在不启动安装包的前提下验证。

## 附录 C：批次 A 修复记录（2026-12-09）

| 项 | 状态 | 实现位置 | 回归测试 |
| --- | --- | --- | --- |
| A1 本地 API 鉴权 | 已修复 | `backend/app/main.py`（`KARAOKE_API_TOKEN` + HTTP 中间件，支持 `X-Karaoke-Token` 与 `?token=`，`/api/health`、`OPTIONS` 豁免）；`electron/main.cjs`（一次性 token 注入 sidecar 并随 `app:get-runtime-info` 下发）；`frontend/src/lib/apiToken.ts`（全局 fetch 包装 + 媒体 URL 追加 token）；`playerApi.ts`、`main.ts`、`types.ts` | `backend/tests/test_api_auth.py`（3 项）、`frontend/src/lib/apiToken.test.mjs`（3 项） |
| A2 `jobs.json` 容错 | 已修复 | `backend/app/job_service.py`：`_read_job_records()` 隔离损坏文件为 `jobs.json.corrupt-*`，单条记录解析失败跳过并告警 | `backend/tests/test_audit_batch_a.py`（2 项） |
| A3 导入歌词入库 | 已修复 | `backend/app/archive.py`：导入时解码（UTF-8/UTF-8 BOM/GB18030）→ 解析 → 写 `lyrics.txt` 与 `manifest.lyrics`；`library.py`：历史导入歌曲缺 `manifest.lines` 时按 `.lrc` 兜底解析 | `backend/tests/test_audit_batch_a.py`（2 项） |
| A4 歌词行索引统一 | 已修复 | `backend/app/lrc.py`：`parse_lrc` 将一行多时间戳展开为多行、跳过纯时间戳占位行，与前端解析语义一致；编辑行号不再受合并文本/空行影响 | `backend/tests/test_audit_batch_a.py`（2 项） |

**验证结果**：后端 274 项通过、前端 81 项通过、`svelte-check` 0 errors / 0 warnings、Electron 36 项通过。

**说明与遗留**：
- 开发态/网页版无 `KARAOKE_API_TOKEN` 时认证关闭，行为与修复前一致；打包态由 Electron 生成并下发 token，因此强制生效。
- 媒体资源（音频、LRC）改用 `?token=` 传递，令牌会出现在本机后端的请求日志中；仅本机可见，后续可改为一次性短期票证。

## 附录 D：批次 B 修复记录（2026-12-09）

| 项 | 状态 | 实现位置 | 回归测试 |
| --- | --- | --- | --- |
| B1 跨站请求防护（P2-S1） | 已修复 | `backend/app/main.py`：新增 `guard_state_changing_requests` 中间件——状态变更请求的 `Origin` 非 `null`/非本机 → 403；除 multipart 导入外必须 `application/json` → 否则 415。前端 8 个无 body 调用补 JSON 头与 `body: '{}'`（`playerApi.ts`、`App.svelte`、`alignmentSetupApi.ts`、`ServiceSettingsDialog.svelte`、`assistantApi.ts`） | `backend/tests/test_audit_batch_b.py`（4 项：403/同源 200/缺 JSON 415/import 豁免） |
| B1 上传大小限制（P2-S2） | 已修复 | `backend/app/library.py`：`MAX_IMPORT_BYTES = 50MB`，`import_song` 超限 413；`main.py`：先查 `Content-Length`，音频与 LRC 均分块读取并限流（LRC 2MB） | `backend/tests/test_audit_batch_b.py`（超限 413、正常导入 200） |
| B2 LLM 地址校验（P2-S3） | 已修复 | `backend/app/settings_store.py`：`normalize_llm_base_url()` + `LlmSettings` 赋值校验（仅 https，本机可 http，禁 userinfo，≤300 字符），旧配置宽松读取不隔离；`assistant_llm.py` 请求前防御性校验；`main.py` 将校验异常转为 422 中文提示 | `backend/tests/test_settings.py` 新增地址校验用例 |
| B3 Key 加密与权限告警（P2-S4） | 已修复 | 新增 `backend/app/secret_store.py`（Windows DPAPI 加解密，非 Windows 原样降级并告警）；`settings_store.py` 写盘加密、读取解密、旧明文兼容；`_restrict_permissions` 失败经 `ServiceSettings.security_warning` 回传；设置对话框顶部显示告警 | `backend/tests/test_secret_store.py`（往返、磁盘无明文、旧明文兼容、ACL 告警） |

**验证结果**：后端 288 项通过、前端 81 项通过、`svelte-check` 0 errors / 0 warnings、Electron 36 项通过。

**说明与遗留**：
- 打包态页面 `Origin: null` 仍被放行（必需），但跨站写入同时受一次性 token 约束；开发态无 token 时仅靠 Origin/JSON 约束，属可接受的本机开发场景。
- 令牌与媒体 URL 仍会出现在本机请求日志；如需进一步收敛可改为短期票证。
- 本批次未包含：`cancel`/完成竞态、任务总超时、删除与对齐子进程协调、LRC 共享锁、GBK 旧文件编辑 500（批次 C）；前端轮询与 Electron 启动项（批次 D）。

## 附录 E：批次 C 修复记录（2026-12-09）

| 项 | 状态 | 实现位置 | 回归测试 |
| --- | --- | --- | --- |
| C1 取消/完成竞态 + 总超时（P2-J1/J2） | 已修复 | `job_service.py`：`cancel()` 用 `expected="running"` 写终态，任务已结束则抛冲突；新增 `MAX_RUNNING_SECONDS=1800`、本地 `max(900, duration*2+300)`，running 任务超时置 failed 并写日志，排队不计时 | `test_audit_batch_c1.py`（竞态、超时） |
| C2 落盘回滚 + `submitting` 回收（P2-J3） | 已修复 | `job_service.py`：`_set_status()` 保存失败回滚内存字段与 `updated_at`；新增 `SUBMITTING_TIMEOUT=300`，超时提交置 `unknown` 并提示手动处理 | `test_audit_batch_c1.py`（回滚、回收） |
| C3 本地引擎残留（P2-J4） | 已修复 | `yue2_engine.py`：`is_available()` 发现进程退出即清引用/日志句柄并继续 HTTP 探测；`_spawn()` 复用存活进程、清理已退出实例 | `test_audit_batch_c1.py`（残留探测） |
| C4 删除与对齐协调（P2-I3） | 已修复 | `archive.py`：删除先落 `.deleting` 墓碑，失败保留墓碑；`library.py`：`list()` 跳过墓碑目录、`delete()` 调用 `forget()`、`create_app` 注入 alignment；`alignment_service.py`：`forget()` 取消排队、`_save_success()` 拒绝写回已删歌曲 | `test_audit_batch_c2.py`（墓碑、删除、forget） |
| C5 歌词写入共享锁（P2-I4） | 已修复 | `archive.py` 新增模块级 `LYRICS_LOCK`（RLock），`record_lyrics`、API 编辑、对齐写回、助手改写统一持有；锁内仅本地文件操作 | `test_audit_batch_c2.py`（编辑链路） |
| C6 导入标题与旧编码（P2-I1/I2） | 已修复 | `main.py`：`title: str = Form("")`；`library.py`：标题清洗并剥离 `.mp3`（不再出现 `.mp3.mp3`）；`_editable_lrc()` 用 `decode_lrc_bytes()` 读取 GBK 旧文件，保存后转为 UTF-8 | `test_audit_batch_c2.py`（标题、GBK 编辑） |

**验证结果**：后端 299 项通过、前端 81 项通过、`svelte-check` 0 errors / 0 warnings、Electron 36 项通过。

**说明与遗留**：
- 删除时不强杀正在运行的 demucs 子进程，但通过 `_abandoned` + 墓碑保证其结束后不写回、列表不复活。
- 总超时为“长时间无进度”口径：云端固定 30 分钟，本地按目标时长估算；排队等待不计入。
- 剩余批次 D：前端轮询超时与保活、Electron 生产环境 `ELECTRON_RENDERER_URL` 信任、日志脱敏、模型文件校验、Electron 权限默认放行。

## 附录 F：批次 D 修复记录（2026-12-09）

| 项 | 状态 | 实现位置 | 回归测试 |
| --- | --- | --- | --- |
| D1 曲库超时与错误可见（P2-F1） | 已修复 | `playerStore.ts`：请求超时 10s（可注入），超时写 `libraryError` 并保留上次列表，成功清除；手动刷新与背景请求分离；请求序号守卫旧响应覆盖 | `playerStore.refresh.test.mjs`（5 例） |
| D2 会话清空/删除与流式竞态（P2-F2） | 已修复 | `ChatPanel.svelte`：外部清空先取消流式并无条件重置；`_lastSyncId` 处理完成后更新；回写前校验会话仍存在；加载请求可中止并丢弃迟到响应 | `streamGuard.test.mjs` 等（清空后丢弃回写） |
| D3 歌词防抖与删/插行串行化（P2-F3） | 已修复 | `playerStore.ts` 新增按 song+index 的保存队列与 `flushSaves`；`LyricsPanel.svelte` 结构变更前先 flush、清定时器，单条失败保留剩余队列并重新拉取 | `playerStore.test.mjs`（3 例） |
| D4 生成提案幂等（P2-F4） | 已修复 | `assistant_tools.py`：提案保留 `request_id`（不再 exclude）；`assistant_service.py`：按 `conversation_id + tool_call_id`／稳定键短路，`JobConflictError` 转返回既有任务，旧提案派生稳定键 | `test_audit_batch_d_idempotency.py`（4 例） |
| D5 Electron 启动与健康加固（P2-E1/E2/E3） | 已修复 | 新增 `electron/startupPolicy.cjs`：打包态忽略 `ELECTRON_RENDERER_URL`、仅放行本机 URL、端口范围校验、smoke 打包需双重开关；`main.cjs`：sidecar 退出记录与最多 2 次退避重启、bootstrap 失败弹框退出、splash 兜底提前注册、健康 nonce；`backendRuntime.cjs` 校验 nonce；`GET /api/health` 返回 nonce/version；`preload.cjs` + `App.svelte` 展示服务断开告警 | `startupPolicy.test.cjs`（8 例）、`test_health.py`、`backendRuntime.test.cjs` |

**验证结果**：后端 305 项通过、前端 90 项通过、`svelte-check` 0 errors / 0 warnings、Electron 44 项通过（含新增 8 项）。

**说明与遗留**：
- 打包冒烟未在本轮执行（需先构建产物）；已为其补 `KARAOKE_SMOKE_ALLOW_PACKAGED=1` 显式开关。
- `npm run dev` 仍走 `KARAOKE_BACKEND_EXTERNAL=1` 直连 8765，外部后端不校验 nonce，行为不变。
- ChatPanel/LyricsPanel 以可抽出的状态机与保存队列覆盖，未引入 DOM 测试环境实例化整组件。
- 剩余批次 E（P3）：日志脱敏、模型文件校验、前端渲染细节、Electron 权限默认放行等，按迭代吸收。

## 附录 G：批次 E（P3）修复记录（2026-12-09）

| 编号 | 状态 | 处理说明 |
| --- | --- | --- |
| P3-01 | 已修复 | `job_service._sanitize_log_line()` 在任务日志入口统一脱敏绝对路径与 `Bearer`/`api_key`/`token` 等；`runninghub_client` 响应体截断前先脱敏 |
| P3-02 | 已修复 | 模型改用完整 SHA256（旁路 `.sha256` 首次信任、不匹配拒绝，按 mtime/size 缓存）；`HF_ENDPOINT` 白名单（modelscope/hf-mirror/huggingface），`aligner_bridge` 同步接入 |
| P3-03 | 已并入 P2-I2 | 见批次 A/C |
| P3-04 | 已修复 | `cancel_generation` 新增可选 `song`（歌名或 ID）；多匹配不取消并要求用 ID；返回被取消任务的歌名 |
| P3-05 | 已修复 | `HistoryPanel` 删除后使在途刷新令牌失效；“新对话”增加进行中锁 |
| P3-06 | 已修复 | `playerStore` 暂停/停止复位 `selectionInFlight` |
| P3-07 | 已修复 | `ChatPanel` 刷新请求改请求槽，`finally` 仅在令牌仍属当前请求时清理 |
| P3-08 | 已修复 | 设置读取 8s 超时与错误态；保存校验按当前引擎条件判断，不再被只读 Workflow ID 挡住 |
| P3-09 | 已修复 | 日志轮询 5s 超时 + `onDestroy` abort，超时后继续下一轮 |
| P3-10 | 已修复 | 歌词时间编辑使用原精度初值，值未变化不提交 |
| P3-11 | 已修复 | 桌面歌词 80ms 同步仅在存在 bridge 且窗口可见时运行 |
| P3-12 | 已修复 | 进度宽度经 `clampPercent` 夹取（0–100，非法按 0） |
| P3-13 | 已修复 | 主窗口与桌面歌词显式 `setPermissionRequestHandler` 默认全拒（无功能需要白名单） |
| P3-14 | 已修复 | splash 改 `sandbox: true`，加严格 CSP，导航与新窗口全部拦截 |
| P3-15 | 已修复 | `shell.openExternal` 走域名白名单，当前项目无固定外链故全部 deny 并 warning |
| P3-16 | 已修复 | 新增 `assertSender()` 校验 `app:*`/`splash:*` 的 senderFrame 来源 |
| P3-17 | 已修复 | `prepare-yue2-engine.ps1` 移除硬编码路径、删除目标限定仓库内、存在 `engine-checksums.json` 时校验 SHA256（单 BOM 保持） |
| P3-18 | 部分修复 | 新增 `scripts/make-sha256sums.ps1` 与 `release:checksums` 生成发布校验文件；代码签名需证书，未实施 |
| P3-19 | 已修复 | `/api/songs/folder` 保留兼容字段并新增 `folder_relative`/`exists`；引擎信息只下发布尔能力，型号固定 `"GPU"`、显存置空 |
| P3-20 | 已修复 | 导入失败同样清空音频与 LRC 文件输入，可重试同一文件 |
| P3-21 | 已修复 | 对齐轮询改为带链号，旧链不能清理/续排，避免双轮询链 |

**验证结果**：后端 328 项通过、前端 95 项通过、`svelte-check` 0 errors / 0 warnings、Electron 51 项通过。

**说明与遗留**：
- P3-02 的哈希采用“首次信任写入”策略，尚无可信官方哈希清单；后续可在 `scripts/engine-checksums.json` 固化已知版本哈希。
- P3-18 代码签名未做（无证书）；已提供发布校验文件生成脚本。
- 组件级 DOM 交互仍未引入浏览器测试环境，前端项以可抽出的状态机/纯函数覆盖。

## 附录 B：与上一轮审计（`audit-codebase-health`）的关系

- 上一轮 P1「流式回答跨会话串写」已通过 `streamGuard` 与相关测试修复，本轮复跑前端 78 项测试通过，未再列为缺陷。
- 上一轮 P1「sidecar 固定 8765 且无身份校验」仍部分存在，本轮拆分为 P2-E3（端口/健康校验）与 P1-01（鉴权）。
- 上一轮已修复的状态同步问题（`ChatPanel` 轮询超时、`playerStore` 刷新锁）本轮回归通过；但 `playerStore` 的 3s 超时策略在慢盘场景下仍构成 P2-F1。
