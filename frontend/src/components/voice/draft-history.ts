import type { DraftVoice } from './draft-voice-tools';

const path = '/api/v1/voicelog/draft-voice/history';
export function historyHeaders() {
  const token = localStorage.getItem('done-token');
  return { 'Content-Type': 'application/json', ...(token ? { Authorization: 'Bearer ' + token } : {}) };
}

export function transcriptWriter(provider: DraftVoice, proposal?: string, room?: string) {
  const session = crypto.randomUUID();
  const pending = new Map<string, { event: string; role: string; text: string; version: number; at: number }>();
  let timer: ReturnType<typeof setTimeout>;
  let last = '';
  let event = '';
  let at = 0;
  let startedAt = 0;
  let failures = 0;
  async function flush() {
    clearTimeout(timer);
    for (const row of [...pending.values()]) {
      try {
        const version = row.version;
        const response = await fetch(path, { method: 'POST', headers: historyHeaders(), keepalive: true,
          body: JSON.stringify({ ...row, provider, proposal, session, room }) });
        if (response.ok) failures = 0;
        else if (response.status >= 400 && response.status < 500 && response.status !== 429) return;
        if (response.ok && version === pending.get(row.event)?.version) pending.delete(row.event);
      } catch { /* Retried on the next flush. */ }
    }
    if (pending.size && failures < 6) timer = setTimeout(flush, 1000 * ++failures);
  }
  let text = '';
  let version = 0;
  function append(role: string, delta: string) {
    if (!delta) return;
    if (last !== role || Date.now()-at > 1700 || text.length + delta.length > 15000) {
      event = crypto.randomUUID(); text = ''; version = 0; startedAt = Date.now() / 1000;
    }
    last = role; at = Date.now(); text += delta; version++;
    pending.set(event, { event, role, text, version, at: startedAt });
    clearTimeout(timer); timer = setTimeout(flush, 650);
  }
  return { session, append, flush };
}

export type HistoryRow = { kind: string; at: number; text?: string; state?: string; message?: string;
  before?: string; after?: string; attachments?: {name: string; url: string}[] };

export async function readHistory(proposal?: string, provider?: DraftVoice, room?: string) {
  const query = new URLSearchParams();
  if (proposal) query.set('proposal', proposal);
  if (room) query.set('room', room);
  if (provider) query.set('provider', provider);
  const response = await fetch(path + '?' + query, { headers: historyHeaders(), cache: 'no-store' });
  if (!response.ok) throw new Error('会話履歴を読めませんでした');
  return response.json() as Promise<HistoryRow[]>;
}
