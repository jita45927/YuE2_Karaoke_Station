/**
 * 把工具事件（tool.start / tool.complete / tool.error）与任务实时状态
 * 映射成聊天面板的展示状态。纯函数，便于用 node:test 覆盖。
 */

export type ToolDisplayTone = 'pending' | 'running' | 'success' | 'failure';

export interface ToolJobView {
  id?: string | null;
  provider?: string | null;
  status?: string | null;
  status_message?: string | null;
  error?: string | null;
  title?: string | null;
  song_title?: string | null;
}

export interface ToolStateInput {
  tool: string;
  status: 'running' | 'complete' | 'error';
  /** tool.complete 的 output，或 tool.error 新增的 output */
  output?: unknown;
  errorDetail?: string;
  legacyDetail?: string;
  legacyJobId?: string | null;
  liveJob?: ToolJobView | null;
}

export interface ToolDisplayState {
  tone: ToolDisplayTone;
  label: string;
  detail: string;
  hint: string;
  confirmWords: string[];
  retryable: boolean;
  jobId: string;
  jobStatus: string;
  jobStatusLabel: string;
  jobTitle: string;
  hasProposal: boolean;
}

export const JOB_STATUS_LABELS: Record<string, string> = {
  queued: '等待提交',
  submitting: '正在提交',
  succeeded: '生成完成',
  failed: '生成失败',
  download_failed: '下载失败（可重试）',
  cancelled: '已取消',
  unknown: '状态待核对',
};

const CONFIRM_STATES = new Set(['confirmation_required', 'needs_confirmation', 'confirm']);
const RUNNING_STATES = new Set([
  'queued',
  'submitting',
  'running',
  'pending',
  'processing',
  'in_progress',
  'started',
]);
const SUCCESS_STATES = new Set(['succeeded', 'success', 'completed', 'complete', 'ok', 'done']);
const FAILURE_STATES = new Set([
  'failed',
  'failure',
  'error',
  'cancelled',
  'canceled',
  'rejected',
  'timeout',
]);

function text(value: unknown): string {
  return typeof value === 'string' ? value.trim() : '';
}

function asRecord(value: unknown): Record<string, unknown> | null {
  return value && typeof value === 'object' && !Array.isArray(value)
    ? (value as Record<string, unknown>)
    : null;
}

function firstJob(body: Record<string, unknown>): Record<string, unknown> | null {
  const single = asRecord(body.job);
  if (single) return single;
  if (Array.isArray(body.jobs)) {
    for (const item of body.jobs) {
      const job = asRecord(item);
      if (job) return job;
    }
  }
  return null;
}

function normalizeWords(value: unknown): string[] {
  if (!Array.isArray(value)) return [];
  const words: string[] = [];
  for (const item of value) {
    const word = text(item);
    if (word && !words.includes(word)) words.push(word);
  }
  return words;
}

function jobStatusLabel(status: string, provider = ''): string {
  if (!status) return '';
  if (status === 'running') {
    return provider === 'local' ? '本地生成中' : '云端生成中';
  }
  return JOB_STATUS_LABELS[status] ?? status;
}

export function describeToolState(input: ToolStateInput): ToolDisplayState {
  const body = asRecord(input.output);
  const state = text(body?.state).toLowerCase();
  const retryable = body?.retryable === true;
  const hint = text(body?.hint);
  const words = normalizeWords(body?.confirm_words);
  const outputJob = body ? firstJob(body) : null;
  const liveJob = input.liveJob ?? null;

  const jobId = text(outputJob?.id) || text(liveJob?.id) || text(input.legacyJobId);
  const jobStatus = (text(liveJob?.status) || text(outputJob?.status)).toLowerCase();
  const jobProvider = text(liveJob?.provider) || text(outputJob?.provider);
  const jobTitle = text(outputJob?.title) || text(outputJob?.song_title);
  const jobError = text(outputJob?.error) || text(liveJob?.error);
  const jobMessage =
    jobError || text(outputJob?.status_message) || text(liveJob?.status_message);
  const outputError = text(body?.error);
  const note = text(body?.note) || text(body?.summary);

  let tone: ToolDisplayTone;
  let label: string;

  if (input.status === 'running') {
    tone = 'running';
    label = '执行中';
  } else if (input.status === 'error') {
    // tool.error 始终失败；retryable 时明确提示可重试
    tone = 'failure';
    label = retryable ? '可重试' : '失败';
  } else if (CONFIRM_STATES.has(state)) {
    // 待确认不是成功：必须显式标注并给出确认词
    tone = 'pending';
    label = '待确认';
  } else if (body?.ok === false || FAILURE_STATES.has(state)) {
    tone = 'failure';
    label =
      retryable ? '可重试' : state === 'cancelled' || state === 'canceled' ? '已取消' : '失败';
  } else if (RUNNING_STATES.has(state)) {
    tone = 'running';
    label = jobStatusLabel(jobStatus, jobProvider) || '执行中';
  } else if (SUCCESS_STATES.has(state)) {
    tone = 'success';
    label =
      jobStatusLabel(jobStatus, jobProvider) || (input.tool === 'generate_music' ? '已登记' : '已完成');
  } else {
    // 旧事件没有 state 时沿用原有展示
    tone = 'success';
    label = input.tool === 'generate_music' ? '已登记' : '已完成';
  }

  // 任务列表的状态比事件更实时；但不允许把待确认改写成成功
  if (liveJob && tone !== 'pending') {
    const liveStatus = text(liveJob.status).toLowerCase();
    if (liveStatus === 'failed' || liveStatus === 'cancelled' || liveStatus === 'canceled') {
      tone = 'failure';
      if (liveStatus === 'failed' && retryable) {
        label = '可重试';
      } else if (liveStatus.startsWith('cancel')) {
        label = '已取消';
      } else {
        label = '失败';
      }
    } else if (liveStatus === 'succeeded' && tone !== 'failure') {
      tone = 'success';
      label = jobStatusLabel(liveStatus, jobProvider);
    } else if (liveStatus && RUNNING_STATES.has(liveStatus) && tone !== 'failure') {
      tone = 'running';
      label = jobStatusLabel(liveStatus, jobProvider) || '执行中';
    }
  }

  let detail = '';
  if (tone === 'pending') {
    detail = note || hint || jobMessage || text(input.legacyDetail);
  } else if (tone === 'failure') {
    detail =
      jobError ||
      outputError ||
      text(input.errorDetail) ||
      text(input.legacyDetail) ||
      jobMessage ||
      note;
  } else {
    detail =
      jobError ||
      jobMessage ||
      note ||
      text(input.legacyDetail) ||
      jobStatusLabel(jobStatus, jobProvider);
  }

  const showJob = Boolean(jobId) && tone !== 'pending';
  const showHint = (tone === 'failure' || tone === 'pending') && hint && hint !== detail ? hint : '';
  const hasProposal =
    tone === 'pending' && body?.proposal !== undefined && body?.proposal !== null;

  return {
    tone,
    label,
    detail,
    hint: showHint,
    confirmWords: tone === 'pending' ? words : [],
    retryable,
    jobId: showJob ? jobId : '',
    jobStatus: showJob ? jobStatus : '',
    jobStatusLabel: showJob ? jobStatusLabel(jobStatus, jobProvider) : '',
    jobTitle: showJob ? jobTitle : '',
    hasProposal,
  };
}
