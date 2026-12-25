import { useAuthStore } from '@/stores/auth-store';
import { refreshSession } from './session-refresh';

// チャットの添付を小分け（8MB ずつ）に送る。スマホアプリ（mobile/resumable-upload.ts）と同じ受け口 /files/transfers。
// 1回で丸ごと送ると、外から見る時の中継（Cloudflare）が 100MB を超えた物を受け取らず、何%かも分からないまま待たされた（2026-12-25 本人の50秒の動画）。
// 切れたら届いた所から続ける。同じ File で呼び直しても続きから始まる。

export const MAX_UPLOAD = 2 * 1024 * 1024 * 1024;
const STALL_MS = 45_000;   // これだけ1バイトも進まなければ切れたとみて送り直す
const TRIES = 6;

export type UploadProgress = { sent: number; total: number; retrying: boolean; from: number };   // from=今回送り始めた所（続きからの時は0でない）
export type Uploaded = { id: string; filename: string; url: string; content_type: string; size: number; created_at: string };
type State = { id?: string; offset: number; chunk_size?: number; result?: Uploaded | null };

export class UploadError extends Error {
  constructor(public status: number, message: string) { super(message); this.name = 'UploadError'; }
}
const stopped = () => new DOMException('Upload cancelled', 'AbortError');

function reason(status: number): string {
  if (status === 401 || status === 403) return 'ログインの期限が切れました。ログインし直してください。';
  if (status === 413) return '大きすぎて送れません（2GBまで）。';
  if (status === 415) return 'この形式のファイルは送れません。';
  if (status === 429) return '送りかけの添付が多すぎます。時間をおいてください。';
  if (status === 507) return '保存先の空きが足りません。';
  return '途中で切れました。もう一度押すと続きから送ります。';
}

function call(method: string, url: string, body: Blob | string | undefined, signal: AbortSignal | undefined, onSent?: (bytes: number) => void): Promise<State & Uploaded> {
  const once = (token: string | null) => new Promise<{ status: number; text: string }>((resolve, reject) => {
    if (signal?.aborted) { reject(stopped()); return; }
    const xhr = new XMLHttpRequest();   // fetch では送った量が分からない
    let timer: ReturnType<typeof setTimeout>;
    const alive = () => { clearTimeout(timer); timer = setTimeout(() => xhr.abort(), STALL_MS); };
    const cancel = () => xhr.abort();
    xhr.open(method, url);
    xhr.withCredentials = true;
    if (token) xhr.setRequestHeader('Authorization', `Bearer ${token}`);
    if (body !== undefined) xhr.setRequestHeader('Content-Type', typeof body === 'string' ? 'application/json' : 'application/octet-stream');
    xhr.upload.onprogress = e => { alive(); onSent?.(e.loaded); };
    xhr.onload = () => resolve({ status: xhr.status, text: xhr.responseText });
    xhr.onerror = () => reject(new UploadError(0, reason(0)));
    xhr.onabort = () => reject(signal?.aborted ? stopped() : new UploadError(0, reason(0)));
    xhr.onloadend = () => { clearTimeout(timer); signal?.removeEventListener('abort', cancel); };
    signal?.addEventListener('abort', cancel);
    alive();
    xhr.send(body);
  });
  return (async () => {
    let response = await once(useAuthStore.getState().token);
    if (response.status === 401) {
      const token = await refreshSession(v => useAuthStore.getState().setToken(v)).catch(() => null);
      if (token) response = await once(token);
    }
    if (response.status < 200 || response.status >= 300) throw new UploadError(response.status, reason(response.status));
    return JSON.parse(response.text);
  })();
}

const started = new WeakMap<File, string>();
const gone = (e: unknown) => e instanceof UploadError && (e.status === 404 || e.status === 410);
const worthRetry = (e: unknown) => e instanceof UploadError && (e.status === 0 || e.status === 400 || e.status === 409 || e.status === 429 || e.status >= 500);

export async function uploadResumable(file: File, onProgress?: (p: UploadProgress) => void, signal?: AbortSignal): Promise<Uploaded> {
  if (!file.size) throw new UploadError(400, '中身を読み込めませんでした。選び直してください。');
  if (file.size > MAX_UPLOAD) throw new UploadError(413, reason(413));
  const base = '/api/v1/files/transfers', total = file.size;
  const tell = (sent: number, retrying = false) => onProgress?.({ sent: Math.min(sent, total), total, retrying, from: begin });
  let failures = 0, sent = 0, begin = 0;
  const steady = async <T>(work: () => Promise<T>): Promise<T> => {
    for (;;) {
      try { return await work(); }
      catch (e) {
        if (!worthRetry(e) || ++failures >= TRIES) throw e;
        tell(sent, true);
        await new Promise(resolve => setTimeout(resolve, Math.min(8000, 1000 * 2 ** (failures - 1))));
        if (signal?.aborted) throw stopped();
      }
    }
  };
  let id = started.get(file), state: State | undefined;
  if (id) {
    try { state = await steady(() => call('GET', `${base}/${id}`, undefined, signal)); }
    catch (e) { if (!gone(e)) throw e; started.delete(file); id = undefined; }
  }
  if (!id || !state) {
    const body = JSON.stringify({ filename: file.name || 'file', size: total, content_type: file.type || 'application/octet-stream' });
    state = await steady(() => call('POST', base, body, signal));
    id = state.id!;
    started.set(file, id);
  }
  const at = `${base}/${id}`;
  begin = sent = state.offset;
  tell(sent);
  let unsure = false;   // 切れた後は、どこまで届いたかを受け側に聞いてから続ける
  while (!state.result && state.offset < total) {
    state = await steady(async () => {
      if (unsure) {
        const now: State = await call('GET', at, undefined, signal);
        unsure = false;
        if (now.offset !== state!.offset || now.result) return now;
      }
      const from = state!.offset, part = file.slice(from, Math.min(total, from + (state!.chunk_size || 8 * 1024 * 1024)));
      sent = from;
      try {
        const next = await call('PUT', `${at}?offset=${from}`, part, signal, bytes => { sent = from + Math.min(bytes, part.size); tell(sent); });
        return { ...state!, ...next };
      } catch (e) { unsure = true; sent = from; throw e; }
    });
    failures = 0;
    sent = state.offset;
    tell(sent);
  }
  const result = state.result || await steady(() => call('POST', `${at}/complete`, undefined, signal));
  tell(total);
  return result;
}

const mb = (bytes: number) => bytes >= 100 * 1048576 ? Math.round(bytes / 1048576).toString() : (bytes / 1048576).toFixed(1);
export const percent = (p?: { sent: number; total: number }) => p && p.total ? Math.min(99, Math.floor(p.sent / p.total * 100)) : 0;

/** 「42%（130 / 310MB）・あと約40秒」。startedAt は送り始めの時刻、now は今の時刻（ミリ秒） */
export function uploadLine(p: UploadProgress | undefined, startedAt: number, now: number): string {
  if (!p) return '準備しています';
  const head = `${percent(p)}%（${mb(p.sent)} / ${mb(p.total)}MB）`;
  if (p.retrying) return `${head}・つなぎ直しています`;
  if (p.sent >= p.total) return `${head}・仕上げています`;
  const seconds = (now - startedAt) / 1000, moved = p.sent - p.from;
  if (seconds < 3 || moved <= 0) return head;
  const left = Math.ceil((p.total - p.sent) / (moved / seconds));
  return `${head}・あと約${left < 60 ? `${Math.max(5, Math.ceil(left / 5) * 5)}秒` : `${Math.ceil(left / 60)}分`}`;
}
