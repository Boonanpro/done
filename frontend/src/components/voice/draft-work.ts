import type { ProposalResponse } from '@/lib/api-client';

export type DraftFile = { name: string; url: string; type?: string };
export type WorkResult = {
  state: 'working' | 'error' | 'done'; message?: string; before: string; after: string;
  to: string | null; subject: string | null; attachments: DraftFile[]; saved?: ProposalResponse;
};
export type WorkContext = {
  proposal?: string; storedBody?: string; subject?: string; to?: string;
  finished: (result: WorkResult, body: string, base: string) => void;
  onWorking?: (working: boolean) => void;
};

export function mergeWork(body: string, before: string, after: string) {
  if (!before) return after ? body + (body ? '\n' : '') + after : body;
  if (!body.includes(before) || body.indexOf(before) !== body.lastIndexOf(before)) return null;
  return body.replace(before, () => after);
}

export async function prepareDraft(args: Record<string, unknown>, body: string, context: WorkContext, signal: AbortSignal) {
  const id = crypto.randomUUID();
  const token = localStorage.getItem('done-token');
  const headers = { 'Content-Type': 'application/json', ...(token ? { Authorization: 'Bearer ' + token } : {}) };
  const url = '/api/v1/voicelog/draft-voice/work';
  const started = await fetch(url, { method: 'POST', headers, signal, body: JSON.stringify({
    id, body, stored_body: context.storedBody, proposal: context.proposal, to: context.to || '', subject: context.subject || '',
    instruction: args.instruction, operation: args.operation || 'combined', sources: args.sources || [], keyword: args.keyword || '', start_date: args.start_date || null,
  }) });
  if (!started.ok) throw new Error('作業を受け付けられませんでした');
  const end = Date.now() + 125000;
  while (Date.now() < end) {
    await new Promise(resolve => setTimeout(resolve, 500));
    const response = await fetch(url + '/' + id, { headers, signal, cache: 'no-store' });
    if (!response.ok) throw new Error('作業の結果を取得できませんでした');
    const result: WorkResult = await response.json();
    if (result.state === 'error') throw new Error(result.message);
    if (result.state === 'done') return result;
  }
  throw new Error('作業の結果を取得できませんでした。送信案を確認してください');
}
