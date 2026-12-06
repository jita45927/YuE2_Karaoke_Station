import test from 'node:test';
import assert from 'node:assert/strict';

import { describeToolState } from './toolViewState.ts';

test('confirmation_required 显示待确认与确认词，不渲染为成功', () => {
  const view = describeToolState({
    tool: 'generate_music',
    status: 'complete',
    output: {
      ok: false,
      state: 'confirmation_required',
      summary: '需要你确认后才会提交',
      hint: '确认后再提交',
      confirm_words: ['好', '可以', '跑吧'],
      job: { id: 'should-not-show', status: 'queued' },
    },
  });
  assert.equal(view.tone, 'pending');
  assert.equal(view.label, '待确认');
  assert.deepEqual(view.confirmWords, ['好', '可以', '跑吧']);
  assert.equal(view.hint, '确认后再提交');
  assert.equal(view.jobId, '');
  assert.notEqual(view.tone, 'success');
});

test('tool.error 且 retryable 显示可重试与 hint，不显示为成功', () => {
  const view = describeToolState({
    tool: 'generate_music',
    status: 'error',
    errorDetail: '提交失败：网络错误',
    output: {
      state: 'failed',
      retryable: true,
      hint: '检查网络后重新提交',
    },
  });
  assert.equal(view.tone, 'failure');
  assert.equal(view.label, '可重试');
  assert.equal(view.retryable, true);
  assert.equal(view.hint, '检查网络后重新提交');
  assert.equal(view.detail, '提交失败：网络错误');
});

test('失败任务即使 tool.complete 也不会显示成功', () => {
  const view = describeToolState({
    tool: 'generate_music',
    status: 'complete',
    output: {
      ok: false,
      state: 'failed',
      error: '生成失败：额度不足',
    },
  });
  assert.equal(view.tone, 'failure');
  assert.equal(view.label, '失败');
  assert.equal(view.detail, '生成失败：额度不足');
});

test('提交成功展示真实任务 ID 与状态', () => {
  const view = describeToolState({
    tool: 'generate_music',
    status: 'complete',
    output: {
      ok: true,
      state: 'queued',
      job: {
        id: 'job-abc-123',
        status: 'queued',
        status_message: '等待提交',
        title: '深夜归途',
      },
    },
  });
  assert.equal(view.tone, 'running');
  assert.equal(view.label, '等待提交');
  assert.equal(view.jobId, 'job-abc-123');
  assert.equal(view.jobStatus, 'queued');
  assert.equal(view.jobStatusLabel, '等待提交');
  assert.equal(view.jobTitle, '深夜归途');
});

test('运行中状态按引擎显示云端或本地', () => {
  const local = describeToolState({
    tool: 'generate_music',
    status: 'complete',
    output: {
      ok: true,
      state: 'running',
      job: { id: 'job-local', status: 'running', provider: 'local' },
    },
  });
  assert.equal(local.label, '本地生成中');
  assert.equal(local.jobStatusLabel, '本地生成中');

  const cloud = describeToolState({
    tool: 'generate_music',
    status: 'complete',
    output: {
      ok: true,
      state: 'running',
      job: { id: 'job-cloud', status: 'running', provider: 'runninghub' },
    },
  });
  assert.equal(cloud.label, '云端生成中');
  assert.equal(cloud.jobStatusLabel, '云端生成中');
});

test('任务列表的实时状态覆盖事件里的旧状态', () => {
  const view = describeToolState({
    tool: 'generate_music',
    status: 'complete',
    output: { ok: true, state: 'queued', job: { id: 'job-1', status: 'queued' } },
    liveJob: { id: 'job-1', status: 'failed', error: '生成失败：云端异常' },
  });
  assert.equal(view.tone, 'failure');
  assert.equal(view.label, '失败');
  assert.equal(view.detail, '生成失败：云端异常');
});

test('明确的失败结果不会被实时任务状态改写成成功', () => {
  const view = describeToolState({
    tool: 'generate_music',
    status: 'complete',
    output: { ok: false, state: 'failed', job: { id: 'job-2', status: 'failed' } },
    liveJob: { id: 'job-2', status: 'succeeded' },
  });
  assert.equal(view.tone, 'failure');
  assert.notEqual(view.label, '生成完成');
});

test('旧 tool.complete 事件没有 state 时保持原有展示', () => {
  const generate = describeToolState({
    tool: 'generate_music',
    status: 'complete',
    output: { ok: true, job: { id: 'job-legacy', status: 'queued' } },
  });
  assert.equal(generate.tone, 'success');
  assert.equal(generate.label, '已登记');
  assert.equal(generate.jobId, 'job-legacy');

  const other = describeToolState({ tool: 'play_song', status: 'complete', output: { ok: true } });
  assert.equal(other.tone, 'success');
  assert.equal(other.label, '已完成');
});

test('执行中的工具显示执行中', () => {
  const view = describeToolState({ tool: 'get_status', status: 'running' });
  assert.equal(view.tone, 'running');
  assert.equal(view.label, '执行中');
});

test('历史记录只有 job_id 时仍能定位任务状态', () => {
  const view = describeToolState({
    tool: 'generate_music',
    status: 'complete',
    legacyDetail: '任务已登记',
    legacyJobId: 'job-restored',
    liveJob: { id: 'job-restored', status: 'succeeded' },
  });
  assert.equal(view.tone, 'success');
  assert.equal(view.label, '生成完成');
  assert.equal(view.jobId, 'job-restored');
});

test('确认词去重并忽略非字符串', () => {
  const view = describeToolState({
    tool: 'generate_music',
    status: 'complete',
    output: {
      state: 'confirmation_required',
      confirm_words: ['好', '好', '', ' 可以 ', 42],
    },
  });
  assert.deepEqual(view.confirmWords, ['好', '可以']);
});

test('非待确认状态不展示确认词', () => {
  const view = describeToolState({
    tool: 'generate_music',
    status: 'error',
    output: { state: 'failed', retryable: true, confirm_words: ['好'] },
  });
  assert.deepEqual(view.confirmWords, []);
});

test('待确认且带 proposal 时标记 hasProposal，供前端渲染「开始生成」按钮', () => {
  const ready = describeToolState({
    tool: 'generate_music',
    status: 'complete',
    output: {
      ok: true,
      state: 'confirmation_required',
      proposal: { type: 'generate', params: {}, summary: { title: '夜路' } },
      confirm_words: ['开始生成'],
    },
  });
  assert.equal(ready.tone, 'pending');
  assert.equal(ready.hasProposal, true);
  assert.equal(ready.jobId, '');

  // 待确认但没有 proposal（讨论/歌词-only 被拒）只给文字提示，不出按钮
  const rejected = describeToolState({
    tool: 'generate_music',
    status: 'complete',
    output: { ok: false, state: 'confirmation_required', confirm_words: ['开始生成'] },
  });
  assert.equal(rejected.tone, 'pending');
  assert.equal(rejected.hasProposal, false);
});
