import { getBackendUrl, JSON_HEADERS, responseError } from './playerApi.ts';
import type { AlignmentSetupState } from './types.ts';

export async function fetchAlignmentSetup(signal?: AbortSignal): Promise<AlignmentSetupState> {
  const backendUrl = await getBackendUrl();
  const response = await fetch(`${backendUrl.replace(/\/$/, '')}/api/alignment/setup`, { signal });
  if (!response.ok) throw await responseError(response, '歌词环境状态读取失败');
  return (await response.json()) as AlignmentSetupState;
}

export async function retryAlignmentSetup(): Promise<AlignmentSetupState> {
  const backendUrl = await getBackendUrl();
  const response = await fetch(`${backendUrl.replace(/\/$/, '')}/api/alignment/setup/retry`, {
    method: 'POST',
    headers: JSON_HEADERS,
    body: '{}',
  });
  if (!response.ok) throw await responseError(response, '歌词环境准备重试失败');
  return (await response.json()) as AlignmentSetupState;
}
