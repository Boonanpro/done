import type { ProposalResponse } from '@/lib/api-client';

export type DraftFile = { name: string; url: string; type?: string };
export type WorkResult = {
  state: 'working' | 'error' | 'done'; message?: string; before: string; after: string;
  to: string | null; subject: string | null; attachments: DraftFile[]; saved?: ProposalResponse;
};
export type WorkContext = {
  room?: string; proposal?: string; storedBody?: string; subject?: string; to?: string;
  finished: (result: WorkResult, body: string, base: string) => void;
  onWorking?: (working: boolean) => void;
};

export function mergeWork(body: string, before: string, after: string) {
  if (!before) return after ? body + (body ? '\n' : '') + after : body;
  if (!body.includes(before) || body.indexOf(before) !== body.lastIndexOf(before)) return null;
  return body.replace(before, () => after);
}

export async function prepareDraft(args: Record<string, unknown>, body: string, context: WorkContext, signal: AbortSignal, identity?: {session: string; provider: string} | null) {
  const id = crypto.randomUUID();
  const token = localStorage.getItem('done-token');
  const headers = { 'Content-Type': 'application/json', ...(token ? { Authorization: 'Bearer ' + token } : {}) };
  const url = '/api/v1/voicelog/draft-voice/work';
  const started = await fetch(url, { method: 'POST', headers, signal, body: JSON.stringify({
    id, body, ...identity, room: context.room, stored_body: context.storedBody, proposal: context.proposal, to: context.to || '', subject: context.subject || '',
    instruction: args.instruction,
  }) });
  if (!started.ok) throw new Error((await started.json().catch(() => ({}))).detail || '作業を受け付けられませんでした');
  const receipt = await started.json() as {id: string};
  while (!signal.aborted) {
    await new Promise(resolve => setTimeout(resolve, 1200));
    const response = await fetch(url + '/' + receipt.id, { headers, signal, cache: 'no-store' });
    if (!response.ok) throw new Error('作業の結果を取得できませんでした');
    const result: WorkResult = await response.json();
    if (result.state === 'error') throw new Error(result.message);
    if (result.state === 'done') return result;
  }
  throw new Error('作業の結果を取得できませんでした。送信案を確認してください');
}
