# API 用量统计功能实施计划

## Context（背景与目标）

用户希望在「应用设置」面板新增一栏「API 用量统计」，点击按钮后可以按「近三天 / 本周 / 近一个月 / 近三个月 / 全部」查看：

- 云端音乐生成（RunningHub）：任务数、消耗积分（consumeCoins）、消耗金额（consumeMoney），附带第三方金额与任务耗时。
- 创作助手 LLM：调用次数、输入 tokens、输出 tokens、总 tokens（已确认：LLM 只显示 token，不显示金额）。

约束与结论：

- 只统计本功能上线后的新数据，历史任务不补录；本地生成不计费、不统计。
- 不需要用户配置任何端口：Electron 启动的后端端口由现有运行时自动提供，统计接口走同一个 `/api`，复用已配置的 RunningHub / LLM 凭据。
- RunningHub `/openapi/v2/query` 响应包含 usage 计费字段；LLM 通过 OpenAI 兼容接口的 `stream_options.include_usage` 获取 token 用量。
- 展示形态：设置对话框内联展开的独立子组件（用户已确认）。

## 后端改动

### 1. 新增 `backend/app/usage_store.py`

`UsageStore(directory: Path)`，文件为 `data/usage/events.jsonl`（追加写、逐行 JSON、RLock + flush + fsync；写失败只告警不影响主流程）。

事件字段：

- 云端：`id="cloud:<job_id>"`、`kind="cloud_music"`、`at`(UTC ISO)、`job_id`、`song_id`、`provider_task_id`、`provider_status`、`consume_coins`、`consume_money`、`third_party_money`、`task_cost_seconds`、`has_usage`。
- LLM：`id="llm:<request_id>:<round>"`、`kind="llm"`、`at`、`request_id`、`round`、`model`、`prompt_tokens`、`completion_tokens`、`total_tokens`、`has_usage`。

核心方法：

- `record_cloud_job(job, usage: dict | None, *, provider_status: str) -> bool`
- `record_llm_call(*, request_id, round_index, model, usage: dict | None) -> bool`
- `stats(period: str, *, now: datetime | None = None) -> dict`

实现要点：

- `__init__` 读取现有文件构建 `_seen: set[str]`，按 `id` 去重（下载重试、重复轮询不会重复计费）。
- 数字字段统一容错：`None`/空串/非数字按 0；金额用 `Decimal` 累加后转 float。
- 读取时跳过空行/坏 JSON/非对象行；文件不存在返回空统计。
- 时段边界：固定 `timezone(timedelta(hours=8))`（Asia/Shanghai，无夏令时，避免 Windows 缺 tzdata）；`3d`=滚动 72h，`week`=本地本周一 00:00，`month`=30 天，`3month`=90 天，`all` 无下界。

### 2. `backend/app/models.py`

新增响应模型（不修改 `GenerationJob`，避免 jobs.json 迁移）：

- `UsagePeriod = Literal["3d","week","month","3month","all"]`
- `CloudUsageStats(tasks, tasks_with_usage, consume_coins, consume_money, third_party_money, task_cost_seconds)`
- `LlmUsageStats(calls, calls_with_usage, prompt_tokens, completion_tokens, total_tokens)`
- `UsageStatsResponse(period, start, end, timezone, cloud, llm)`

### 3. `backend/app/runninghub_client.py`

`query()` 保持返回 `usage`，同时把根层可能存在的 `consumeMoney` / `consumeCoins` / `thirdPartyConsumeMoney` / `taskCostTime` 合并进 usage 字典（文档展示层级不完全一致，做兼容）。

### 4. `backend/app/job_service.py`

- 构造函数新增 `usage_store: UsageStore | None = None`，默认 None（现有测试不受影响）。
- `_poll()` 在计算 `provider_status` 后、进入 SUCCESS/FAILED/CANCELLED 分支前，对云端终态调用 `record_cloud_job(job, result.get("usage"), provider_status=...)`。
  - 放在下载/节点检查之前：生成完成但下载失败也已产生费用。
  - 无 usage 时仍记一条 0 费用事件，保证任务数准确。
  - `_poll()` 对 `provider == "local"` 已提前返回，本地任务不会记录。
  - 异常只记日志，不影响轮询。

### 5. `backend/app/assistant_llm.py`

- 请求 payload 增加 `stream_options: {"include_usage": true}`。
- 流式解析：在 `choices` 判空前捕获 `chunk["usage"]`（OpenAI 的 usage-only 最终块 choices 为空）；`done` 事件增加 `"usage"`。
- 新增 `_normalize_usage()`：读取 `prompt_tokens`/`completion_tokens`/`total_tokens`（兼容 `input_tokens`/`output_tokens`），缺失时 total 用前两者相加。
- 非流式回退 `_whole_message()` 同时解析 `payload["usage"]`。
- 兼容降级：若首次请求因 `stream_options` / `include_usage` 被 400/422 拒绝，去掉该字段立即重试一次（不占用现有 3 次网络重试额度）。

### 6. `backend/app/assistant_service.py`

- 构造函数新增 `usage_store: UsageStore | None = None`。
- 在每轮 `for chunk in self.llm.stream(...)` 中记录 done 事件的 usage；正常收到 done 后调用 `record_llm_call(request_id=prepared.request_id, round_index=..., model=prepared.settings.model, usage=...)`。
- 流式异常/客户端断开不计数（避免把失败请求计入调用次数）；记录失败只告警。

### 7. `backend/app/main.py`

- `create_app()` 新增可选参数 `usage_store: UsageStore | None = None`；未传入时创建 `UsageStore(data_dir / "usage")`。
- 将同一个实例注入 `GenerationJobService` 与 `AssistantService`（构造时传入，或创建后赋值），并挂到 `application.state.usage_store`。
- 新增路由：`GET /api/usage/stats?period=week`（Literal 校验，非法值 422），返回 `UsageStatsResponse`。

## 前端改动

### 1. 新增 `frontend/src/lib/UsageStatsPanel.svelte`

- 根节点为 `<fieldset class="usage-panel">`，按钮全部 `type="button"`（组件位于设置 `<form>` 内，避免触发保存）。
- 初始折叠：标题「API 用量统计」+ 说明「仅统计功能上线后的新数据；本地生成不计费、不统计」+「查看用量/收起」按钮（`aria-expanded`/`aria-controls`）。
- 展开后显示 5 个时段按钮（近三天/本周/近一个月/近三个月/全部），`aria-pressed` + 选中态；切换立即请求。
- 展示两张卡片：
  - 云端生成：任务数、消耗积分、消耗金额、第三方金额、总耗时；
  - LLM：调用次数、输入 tokens、输出 tokens、总 tokens。
- 状态：加载中保留旧数据、错误 `role="alert"` + 重试、空数据显示提示；`tasks > tasks_with_usage`、`calls > calls_with_usage` 时提示“部分任务/调用未返回明细”。
- 数字格式：整数千分位、金额/积分 2 位小数、耗时转「X 分 Y 秒」。
- 样式只用 CSS 变量（`--line`、`--accent`、`--accent-rgb`、`--accent-soft`、`--muted` 等），禁止 `:global()` 与硬编码十六进制颜色；窄屏时段按钮换行。

### 2. `frontend/src/lib/ServiceSettingsDialog.svelte`

- 顶部 `import UsageStatsPanel`。
- 在「OpenAI 兼容大模型」`</fieldset>` 之后、「歌词对齐模型」之前插入 `<UsageStatsPanel />`（约 L535-537）。
- 其余逻辑与样式不改动；主文件只增加 2-3 行，保持低于 800 行硬上限。

### 3. `frontend/src/lib/types.ts`

新增 `UsagePeriod`、`UsageStatsResponse`、`CloudUsageStats`、`LlmUsageStats` 类型（与后端字段一致）。

### 4. `frontend/src/lib/playerApi.ts`

新增 `fetchUsageStats(period, signal?)`，复用 `getBackendUrl()` 与文件内 `responseError()`；请求 `/api/usage/stats?period=...`。

## 测试计划

- 新增 `backend/tests/test_usage_store.py`：字符串金额解析、按 job_id 去重、无 usage 记 0 费用、LLM token 汇总、`week` 周一 00:00 边界、3/30/90 天滚动边界、坏行跳过、写失败不抛异常。
- 新增 `backend/tests/test_usage_api.py`：空数据全 0、注入事件后聚合正确、非法 period 422。
- 修改 `backend/tests/test_jobs.py`：云端 SUCCESS/FAILED 记录一次；下载失败重试后仍只有一条；本地任务不产生云端事件。
- 修改 `backend/tests/test_assistant.py`：流式 usage-only 最终块解析、`stream_options` 发送、400 降级重试、非流式 usage、AssistantService 每轮记录。
- 前端：`npm run check`（Svelte/TS），`npm test`（现有逻辑回归）。

## 验证方式

1. `python -m unittest discover -s backend/tests` 全量通过。
2. `npm run check` 通过。
3. 本地启动应用（或 dev），生成一首云端歌曲，完成后打开 设置 → API 用量统计 → 本周：云端任务数 +1，积分/金额与 RunningHub 控制台一致（无 usage 时显示 0 并提示无明细）；与助手对话几轮后 LLM 调用次数与 token 增加。
4. 切换 5 个时段确认边界合理；重启应用后统计数据仍在（data/usage/events.jsonl）。

## 风险与说明

- 不修改 GenerationJob / jobs.json；升级后旧任务不补录。升级时仍在运行的任务完成后会计入。
- LLM 若接口不返回 usage（或拒绝 stream_options），调用次数仍记录、token 为 0，并显示“部分调用未返回明细”。
- 用户在本地取消的云端任务可能未走查询终态，暂不记录；后续可按需补充。
- 仅单后端进程写入，RLock 足够；不引入数据库或新依赖。
