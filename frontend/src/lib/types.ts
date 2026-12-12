export type ISODateTime = string;

export type SongStatus = 'generating' | 'ready' | 'failed' | 'unknown';
export type LyricsStatus =
  | 'missing'
  | 'pending'
  | 'processing'
  | 'ready'
  | 'estimated'
  | 'instrumental'
  | 'failed';

export interface Song {
  id: string;
  title: string;
  status: SongStatus;
  lyrics_status: LyricsStatus;
  duration_seconds: number | null;
  audio_url: string | null;
  lyrics_url: string | null;
  created_at: ISODateTime;
  updated_at: ISODateTime;
  error: string | null;
  lyrics_error?: string | null;
  /** 生成中任务的实时进度百分比与阶段说明 */
  progress?: number | null;
  status_message?: string | null;
  /** 已生成但音频取回失败：可只重试下载，不重新生成 */
  can_retry_download?: boolean;
}

export type GenerationJobStatus =
  | 'queued'
  | 'submitting'
  | 'running'
  | 'succeeded'
  | 'failed'
  | 'download_failed'
  | 'cancelled'
  | 'unknown';

export type ChainOfThoughtMode = 'full' | 'melody' | 'off';

export interface GenerationRequest {
  title: string;
  style: string;
  lyrics: string;
  duration_seconds: number;
  cot: ChainOfThoughtMode;
  steps: number;
  cfg: number;
  seed: number;
  abc: string;
  lm_seed: number | null;
}

export interface CreateGenerationJobRequest extends GenerationRequest {
  request_id?: string | null;
}

export interface GenerationJob {
  id: string;
  song_id: string;
  provider: 'runninghub' | 'local';
  provider_task_id: string | null;
  status: GenerationJobStatus;
  request_id: string | null;
  request: GenerationRequest;
  progress: number | null;
  status_message: string | null;
  error: string | null;
  batch_id: string | null;
  batch_index: number | null;
  batch_size: number | null;
  created_at: ISODateTime;
  updated_at: ISODateTime;
}

export interface GenerationProposalSummary {
  title?: string;
  style?: string;
  lyrics_lines?: number;
  duration_seconds?: number;
  bpm?: number;
  seed?: number;
  song_id?: string;
}

/** 助手 prepare 阶段产出的生成提案：参数已校验、自审通过，但尚未登记任务。 */
export interface GenerationProposal {
  type: 'generate' | 'regenerate';
  params: Record<string, unknown>;
  summary: GenerationProposalSummary;
  audit?: Record<string, unknown>;
}

export interface GenerationBatchItemResult {
  tool_call_id: string | null;
  job: GenerationJob;
}

export interface GenerationBatchResult {
  batch_id: string;
  items: GenerationBatchItemResult[];
}

export interface LyricsLine {
  start_seconds: number;
  text: string;
  estimated: boolean;
  confidence: number | null;
}

export interface LyricsAlignmentStats {
  lyric_chars?: number;
  asr_chars?: number;
  matched?: number;
  coverage: number;
  elapsed_seconds?: number;
  low_confidence_lines?: number[];
}

export interface LyricsBackendInfo {
  separation?: string;
  alignment?: string;
  model?: string;
  device?: string;
  compute_type?: string;
  degraded?: boolean;
}

export interface LyricsState {
  song_id: string;
  status: LyricsStatus;
  lines: LyricsLine[];
  low_confidence_line_indexes: number[];
  stats?: LyricsAlignmentStats | null;
  backend?: LyricsBackendInfo | null;
  error: string | null;
  updated_at: ISODateTime | null;
}

export type AssistantToolName =
  | 'generate_music'
  | 'get_status'
  | 'cancel_generation'
  | 'play_song'
  | 'stop_playback'
  | 'get_song_info'
  | 'retry_lyrics_alignment'
  | 'get_song_lrc'
  | 'update_song_lrc';

export type AssistantSseEvent =
  | { type: 'message.start'; message_id: string }
  | { type: 'message.delta'; message_id: string; delta: string }
  | { type: 'message.complete'; message_id: string }
  /** 主回复结束后由独立小请求生成的可点击下一步建议；失败时不会出现 */
  | { type: 'suggestions'; message_id: string; items: string[] }
  | {
      type: 'tool.start';
      tool_call_id: string;
      tool: AssistantToolName;
      input: unknown;
    }
  | {
      type: 'tool.complete';
      tool_call_id: string;
      tool: AssistantToolName;
      output: unknown;
    }
  | {
      type: 'tool.error';
      tool_call_id: string;
      tool: AssistantToolName;
      error: string;
      /** 后端结构化失败信息（state/retryable/hint/job 等），旧事件可能没有 */
      output?: unknown;
    }
  | { type: 'generation.updated'; job: GenerationJob }
  | { type: 'song.updated'; song: Song }
  | { type: 'playback'; event: PlaybackEvent }
  | { type: 'error'; message: string };

export type PlaybackMode = 'repeat-one' | 'sequential' | 'shuffle';

export interface PlaybackState {
  song_id: string | null;
  playing: boolean;
  position_seconds: number;
  duration_seconds: number;
  volume: number;
  muted: boolean;
  mode: PlaybackMode;
}

export type PlaybackEvent =
  | { type: 'play'; song_id?: string }
  | { type: 'pause' }
  | { type: 'stop' }
  | { type: 'previous' }
  | { type: 'next' }
  | { type: 'seek'; position_seconds: number }
  | { type: 'volume'; volume: number }
  | { type: 'mute'; muted: boolean }
  | { type: 'mode'; mode: PlaybackMode }
  | { type: 'state'; state: PlaybackState };

export interface AssistantChatRequest {
  message: string;
  conversation_id?: string | null;
  request_id?: string | null;
}

export interface AssistantToolRecord {
  tool_call_id: string;
  tool: AssistantToolName;
  status: 'complete' | 'error';
  detail: string;
  job_id: string | null;
  state?: string;
  proposal?: GenerationProposal | null;
}

export interface AssistantConversationMessage {
  id: string;
  role: 'user' | 'assistant';
  content: string;
  request_id?: string;
  created_at: ISODateTime;
  tools?: AssistantToolRecord[];
}

export interface AssistantConversationSummary {
  id: string;
  title: string;
  created_at: ISODateTime;
  updated_at: ISODateTime;
  count: number;
}

export interface AssistantConversation {
  id: string;
  title: string;
  created_at: ISODateTime;
  updated_at: ISODateTime;
  messages: AssistantConversationMessage[];
}

export interface AssistantMemoryFact {
  key: string;
  value: string;
  updated_at?: ISODateTime;
}

export interface AssistantMemory {
  facts: AssistantMemoryFact[];
  updated_at?: ISODateTime | null;
}

export interface SystemUsageSample {
  percent: number;
  used_mib?: number;
  total_mib?: number;
}

export interface SystemStats {
  cpu: { percent: number | null };
  memory: SystemUsageSample | null;
  vram: SystemUsageSample | null;
}

export type AssistantEventCallback = (event: AssistantSseEvent) => void | Promise<void>;

export type AlignmentModelSize = 'small' | 'medium' | 'large-v3';
export type GenerationEngine = 'api' | 'local';
/** release=队列空闲 30 秒后释放；resident=常驻；idle=空闲 N 分钟后释放 */
export type VramPolicy = 'release' | 'resident' | 'idle';

export interface ServiceSettings {
  generation_engine: GenerationEngine;
  runninghub_workflow_id: string;
  has_runninghub_key: boolean;
  llm_base_url: string;
  llm_model: string;
  has_llm_key: boolean;
  alignment_model_size: AlignmentModelSize;
  vram_policy: VramPolicy;
  vram_idle_minutes: number;
  /** 本地主模型规格：q5_k_m / q6_k / q8_0 */
  local_model_variant: string;
  /** 后端无法收紧设置文件权限时的提示，正常为 null */
  security_warning?: string | null;
}

export interface UpdateSettingsRequest {
  generation_engine?: GenerationEngine;
  runninghub_workflow_id?: string;
  runninghub_api_key?: string;
  llm_base_url?: string;
  llm_model?: string;
  llm_api_key?: string;
  alignment_model_size?: AlignmentModelSize;
  vram_policy?: VramPolicy;
  vram_idle_minutes?: number;
  local_model_variant?: string;
}

export interface LocalEngineDownloadFile {
  name: string;
  downloaded: number;
  total: number;
  done: boolean;
}

export interface LocalEngineDownload {
  state: 'idle' | 'downloading' | 'ready' | 'failed';
  message: string;
  downloaded_bytes: number;
  total_bytes: number;
  percent: number;
  files: LocalEngineDownloadFile[];
  error: string | null;
  updated_at: string;
}

export type UsagePeriod = '3d' | 'week' | 'month' | '3month' | 'all';

export interface CloudUsageStats {
  tasks: number;
  tasks_with_usage: number;
  consume_coins: number;
  consume_money: number;
  third_party_money: number;
  task_cost_seconds: number;
}

export interface LlmUsageStats {
  calls: number;
  calls_with_usage: number;
  prompt_tokens: number;
  completion_tokens: number;
  total_tokens: number;
}

export interface UsageStatsResponse {
  period: UsagePeriod;
  start: string | null;
  end: string;
  timezone: string;
  cloud: CloudUsageStats;
  llm: LlmUsageStats;
}

export interface LocalModelVariantInfo {
  id: string;
  label: string;
  file_name: string;
  size: number;
  downloaded: boolean;
  selected: boolean;
}

export interface LocalEngineState {
  installed: boolean;
  running: boolean;
  models_ready: boolean;
  /** 当前选中的主模型规格 */
  variant: string;
  /** 可选规格及各规格的下载状态 */
  variants: LocalModelVariantInfo[];
  /** 引擎运行中实际使用的计算后端，如 CUDA0 / Vulkan0 / CPU；未运行时为 null */
  device?: string | null;
  url: string;
  engine_dir: string | null;
  model_dir: string;
  download: LocalEngineDownload | null;
}

export interface LocalGpuInfo {
  /** true=满足；false=明确不满足；null=无法确认，首次本地生成时复核 */
  supported: boolean | null;
  /** 出于信息收敛固定返回 "GPU"，不再暴露具体显卡型号 */
  name: 'GPU' | null;
  /** 出于信息收敛固定返回 null，不再暴露显存数值 */
  total_mib: null;
  source: string;
  reason: string;
  /** 显存 ≥ 8 GB 才允许常驻；null 表示无法确认 */
  resident_allowed: boolean | null;
}

export interface GenerationEngineState {
  selected: GenerationEngine;
  local: LocalEngineState;
  hardware?: LocalGpuInfo;
}

export interface HealthResponse {
  status: 'ok';
  service: 'karaoke-backend';
}

export type AlignmentSetupPhase =
  | 'idle'
  | 'checking'
  | 'installing_python'
  | 'creating_environment'
  | 'installing_dependencies'
  | 'downloading_demucs'
  | 'downloading_whisper'
  | 'validating'
  | 'ready'
  | 'error';

export type ComputeDevice = 'cpu' | 'cuda';
export type ComputeDevicePreference = 'auto' | ComputeDevice;

export interface AlignmentDeviceState {
  cuda_available: boolean;
  device: ComputeDevice;
  preference: ComputeDevicePreference;
}

export interface AlignmentSetupState {
  status: 'idle' | 'running' | 'ready' | 'error';
  phase: AlignmentSetupPhase;
  message: string;
  detail: string | null;
  percent: number | null;
  error: string | null;
  updated_at: ISODateTime | null;
}

export type DesktopIpcChannel =
  | 'app:get-runtime-info'
  | 'backend:status'
  | 'desktop-lyrics:get-snapshot'
  | 'desktop-lyrics:show'
  | 'desktop-lyrics:hide'
  | 'desktop-lyrics:set-locked'
  | 'desktop-lyrics:update-appearance'
  | 'desktop-lyrics:sync-state'
  | 'desktop-lyrics:get-renderer-snapshot'
  | 'desktop-lyrics:settings-changed'
  | 'desktop-lyrics:renderer-update';

export interface DesktopLyricsLine {
  text: string;
  start_seconds: number;
}

export interface DesktopLyricsPlaybackState {
  song_id: string | null;
  status: LyricsStatus;
  playing: boolean;
  position_seconds: number;
  current_line: DesktopLyricsLine | null;
  next_line: DesktopLyricsLine | null;
  // 切歌过渡期：歌词状态尚未匹配当前歌曲，桌面歌词保持空白避免闪烁
  lyrics_pending: boolean;
}

export type DesktopLyricsAlignment = 'left' | 'center' | 'right';

export interface DesktopLyricsAppearance {
  fontSize: number;
  color: string;
  opacity: number;
  strokeWidth: number;
  strokeColor: string;
  shadow: boolean;
  shadowBlur: number;
  /** 歌词框宽度（像素），对应桌面歌词窗口宽度 */
  windowWidth: number;
  /** 歌词文本对齐方式 */
  alignment: DesktopLyricsAlignment;
}

export type DesktopLyricsAppearancePatch = Partial<DesktopLyricsAppearance>;

export interface DesktopLyricsSnapshot {
  visible: boolean;
  locked: boolean;
  position: { x: number | null; y: number | null };
  appearance: DesktopLyricsAppearance;
  state: DesktopLyricsPlaybackState;
}

export interface DesktopLyricsBridge {
  getSnapshot(): Promise<DesktopLyricsSnapshot>;
  show(): Promise<DesktopLyricsSnapshot>;
  hide(): Promise<DesktopLyricsSnapshot>;
  setLocked(locked: boolean): Promise<DesktopLyricsSnapshot>;
  updateAppearance(patch: DesktopLyricsAppearancePatch): Promise<DesktopLyricsSnapshot>;
  setBoundsGuide(visible: boolean): Promise<boolean>;
  syncState(state: DesktopLyricsPlaybackState): Promise<DesktopLyricsSnapshot>;
  onSettingsChanged(callback: (snapshot: DesktopLyricsSnapshot) => void): () => void;
  onTogglePlayback(callback: () => void): () => void;
}

export interface DesktopLyricsRendererBridge {
  getSnapshot(): Promise<DesktopLyricsSnapshot>;
  onUpdate(callback: (snapshot: DesktopLyricsSnapshot) => void): () => void;
  onBoundsGuide(callback: (visible: boolean) => void): () => void;
  startDrag(): Promise<boolean>;
  endDrag(): Promise<boolean>;
  setPassthrough(ignore: boolean): Promise<boolean>;
  requestTogglePlayback(): Promise<boolean>;
}

export interface DesktopRuntimeInfo {
  platform: 'win32' | 'darwin' | 'linux';
  backend_url: string;
  /** 打包态 sidecar 的一次性访问令牌；开发态/网页版为空或缺失 */
  api_token?: string;
  electron_version: string;
}

export interface BackendStatus {
  online: boolean;
  /** 服务停止等需要展示给用户的中文说明 */
  message?: string;
}

export type UpdateStatus =
  | 'idle'
  | 'unsupported'
  | 'checking'
  | 'up-to-date'
  | 'available'
  | 'downloading'
  | 'ready'
  | 'installing'
  | 'error';

export interface UpdateProgress {
  received: number;
  total: number;
  percent: number | null;
}

export interface UpdateState {
  status: UpdateStatus;
  /** 开发态通常为 false，界面据此隐藏更新入口 */
  supported: boolean;
  current_version: string;
  latest_version: string | null;
  notes: string;
  released_at: string;
  installer_name: string;
  installer_size: number;
  source: string;
  error: string;
  progress: UpdateProgress;
}

export interface DesktopUpdateBridge {
  getState(): Promise<UpdateState>;
  check(): Promise<UpdateState>;
  download(): Promise<UpdateState>;
  install(): Promise<UpdateState>;
  onStatus(callback: (state: UpdateState) => void): () => void;
}

export interface DesktopBridge {
  getRuntimeInfo(): Promise<DesktopRuntimeInfo>;
  onBackendStatus(callback: (status: BackendStatus) => void): () => void;
  desktopLyrics: DesktopLyricsBridge;
  /** 旧版本预加载脚本没有该字段，调用前需判空 */
  update?: DesktopUpdateBridge;
}
