'use client';

import { useEffect, useRef, useState } from 'react';
import { mergeWork, prepareDraft, type WorkContext } from './draft-work';
import { useCall } from './call-provider';
import { draftVoiceNames, type DraftVoice } from './draft-voice-tools';
import { connectDraftVoice } from './draft-voice-session';

import { readHistory, transcriptWriter, type HistoryRow } from './draft-history';

let microphoneOwner: AbortController | null = null;

/** Local input check. The microphone is shared with both editors and the samples stay on the device. */
export function MicrophoneCheck() {
  const [notice, setNotice] = useState('');
  const [running, setRunning] = useState(false);
  const checking = useRef<AbortController | null>(null);
  useEffect(() => {
    const leave = () => checking.current?.abort();
    window.addEventListener('pagehide', leave);
    return () => { leave(); window.removeEventListener('pagehide', leave); };
  }, []);
  async function check() {
    if (microphoneOwner) { setNotice('先に使用中の音声を終了してください'); return; }
    const owner = new AbortController();
    checking.current = microphoneOwner = owner;
    let stream: MediaStream | undefined;
    let context: AudioContext | undefined;
    let timer: ReturnType<typeof setInterval> | undefined;
    owner.signal.addEventListener('abort', () => {
      clearInterval(timer);
      stream?.getTracks().forEach(track => track.stop());
      if (context) void context.close();
      if (microphoneOwner === owner) microphoneOwner = null;
      checking.current = null;
      setRunning(false);
    }, { once: true });
    setRunning(true);
    setNotice('マイクに接続中…');
    try {
      stream = await navigator.mediaDevices.getUserMedia({ audio: { echoCancellation: true, noiseSuppression: true } });
      if (owner.signal.aborted) { stream.getTracks().forEach(track => track.stop()); return; }
      context = new AudioContext();
      const analyser = context.createAnalyser();
      context.createMediaStreamSource(stream).connect(analyser);
      await context.resume();
      if (owner.signal.aborted) return;
      const samples = new Float32Array(analyser.fftSize);
      setNotice('マイクに向かって話してください');
      const end = performance.now() + 5000;
      let voiced = 0;
      timer = setInterval(() => {
        analyser.getFloatTimeDomainData(samples);
        const energy = samples.reduce((sum, x) => sum + x * x, 0) / samples.length;
        if (energy > 0.00003) voiced++;
        if (voiced >= 4 || performance.now() >= end) {
          setNotice(voiced >= 4 ? 'マイクに音が届きました' : '音を確認できませんでした。近くでもう一度話してください');
          owner.abort();
        }
      }, 80);
    } catch {
      if (!owner.signal.aborted) { setNotice('マイクを開けませんでした。アプリのマイクの許可を確認してください'); owner.abort(); }
    }
  }
  return <div className="flex flex-wrap items-center gap-3 text-sm">
    <button type="button" disabled={running} onClick={() => void check()} className="rounded-lg border px-3 py-2">マイクを確認</button>
    <span role="status">{notice}</span>
  </div>;
}

export function DraftVoiceControls({ body, onEdit, model, work, disabled = false }: {
  body: string; onEdit: (body: string) => void; model?: DraftVoice; work?: WorkContext; disabled?: boolean;
}) {
  const [active, setActive] = useState<DraftVoice | null>(null);
  const [notice, setNotice] = useState('');
  const [lastEdit, setLastEdit] = useState<{ before: string; after: string } | null>(null);
  const current = useRef({ body, onEdit, disabled, work });
  current.current = { body, onEdit, disabled, work };
  const controller = useRef<AbortController | null>(null);
  const [rows, setRows] = useState<HistoryRow[]>([]);
  const [historyError, setHistoryError] = useState('');
  const identity = useRef<{session: string; provider: DraftVoice} | null>(null);
  const [workNotice, setWorkNotice] = useState('');
  const task = useRef<AbortController | null>(null);
  const notify = useRef<((result: string) => void) | null>(null);
  useEffect(() => () => { task.current?.abort(); }, []);

  function delegate(args: Record<string, unknown>) {
    const { body: base, work: context } = current.current;
    if (!context || typeof args.instruction !== 'string') return { error: '頼みの内容を確認してください' };
    if (task.current) return { error: '先に頼まれた資料を準備中です' };
    const job = new AbortController();
    task.current = job;
    context.onWorking?.(true);
    setWorkNotice('作業中　' + args.instruction);
    const report = (message: string) => {
      setWorkNotice(message);
      notify.current?.('送信案の作業結果を本人に一言伝えてください。' + message);
    };
    void prepareDraft(args, base, context, job.signal, identity.current).then(result => {
      if (job.signal.aborted) return;
      const latest = current.current.body;
      const merged = mergeWork(latest, result.before, result.after);
      const body = result.saved && (latest === base || latest === result.saved.content) ? result.saved.content : merged ?? latest;
      current.current.body = body;
      current.current.work?.finished(result, body, base);
      setLastEdit(body !== base && latest === base ? {before: base, after: body} : null);
      const changed = [result.attachments.length ? '資料を添付しました' : '',
        result.subject !== null ? '件名を直しました' : '', result.to !== null ? '宛先を直しました' : '',
        result.before || result.after ? (merged === null ? '同じ箇所の手直しを残しました' : '本文に反映しました') : ''];
      report(changed.filter(Boolean).join('。') || result.message || '作業を終えました');
    }).catch(error => {
      if (!job.signal.aborted) report(error instanceof Error ? error.message : '準備できませんでした');
    }).finally(() => { task.current = null; context.onWorking?.(false); });
    return { accepted: true, state: '準備中' };
  }
  const call = useCall();

  function stop(message = '') {
    notify.current = null;
    controller.current?.abort();
    if (microphoneOwner === controller.current) microphoneOwner = null;
    controller.current = null;
    setActive(null);
    setNotice(message);
  }
  useEffect(() => {
    const leave = () => stop();
    window.addEventListener('pagehide', leave);
    return () => { leave(); window.removeEventListener('pagehide', leave); };
  }, []);
  useEffect(() => { if (call.room || disabled) stop(); }, [call.room, disabled]);

  async function start(provider: DraftVoice) {
    if (call.room || microphoneOwner) { setNotice('先に使用中の音声を終了してください'); return; }
    if (!navigator.mediaDevices?.getUserMedia) { setNotice('マイクを使用できるブラウザで開いてください'); return; }
    const owner = new AbortController();
    controller.current = microphoneOwner = owner;
    setActive(provider);
    setNotice('マイクに接続中…');
    const fail = (message: string) => { if (!owner.signal.aborted) stop(message); };
    const timer = setTimeout(() => fail('接続がタイムアウトしました'), 45000);
    owner.signal.addEventListener('abort', () => clearTimeout(timer), { once: true });
    try {
      const history = transcriptWriter(provider, current.current.work?.proposal, current.current.work?.room);
      identity.current = { session: history.session, provider };
      owner.signal.addEventListener('abort', () => { void history.flush(); }, { once: true });
      let request = '', heardAt = 0, assistantSpoke = false;
      await connectDraftVoice(provider, {
        transcript: (role, words) => {
          history.append(role, words);
          if (role === 'user') {
            if (performance.now() - heardAt > 1900 || assistantSpoke) request = '';
            request = (request + words).slice(-3000);
            heardAt = performance.now(); assistantSpoke = false;
          } else if (words.trim()) assistantSpoke = true;
        },
        signal: owner.signal,
        ready: result => { notify.current = result; clearTimeout(timer); setNotice('話してください'); },
        failed: fail,
        tool: (name, args) => {
          if (owner.signal.aborted || current.current.disabled) return { error: '編集を終了しました' };
          if (name === 'read_draft') return { body: current.current.body, to: current.current.work?.to,
            subject: current.current.work?.subject, working: !!task.current };
          if (name === 'prepare_draft') return delegate({ instruction: request.trim() || args.instruction });
          return { error: 'この操作は使えません' };
        },
      });
    } catch (error) {
      const message = error instanceof Error && error.name === 'NotAllowedError'
        ? 'マイクの使用を許可してください' : error instanceof Error && error.message.includes('ログイン')
          ? error.message : '音声に接続できませんでした。もう一度開始してください';
      fail(message);
    }
  }
  // The native Home gesture can start one call once this room has mounted.
  const startRef = useRef(start);
  startRef.current = start;
  useEffect(() => {
    if (model !== 'gemini' || !work?.room || work.proposal || disabled || call.room) return;
    const host = (window as Window & { ReactNativeWebView?: { postMessage: (message: string) => void } }).ReactNativeWebView;
    if (!host) return;
    const begin = () => { if (!document.hidden) void startRef.current('gemini'); };
    window.addEventListener('dan-start-gemini', begin, { once: true });
    host.postMessage('dan-gemini-ready:' + window.location.href);
    return () => window.removeEventListener('dan-start-gemini', begin);
  }, [model, work?.room, work?.proposal, disabled, call.room]);

  const models: DraftVoice[] = model ? [model] : ['live', 'gemini'];
  return <div className="flex flex-wrap items-center gap-2">
    {models.map(provider => <button type="button" key={provider} disabled={disabled || !!active && active !== provider}
      className="rounded-lg border border-current/25 px-3 py-2 text-sm font-medium disabled:opacity-40"
      onClick={() => active ? stop('音声を終了しました') : void start(provider)}>
      {active === provider ? '音声を終了' : draftVoiceNames[provider] + ' で話す'}
    </button>)}
    {lastEdit && lastEdit.after === body && !disabled && <button type="button"
      className="rounded-lg px-2 py-2 text-sm underline" onClick={() => {
        current.current.body = lastEdit.before;
        onEdit(lastEdit.before);
        setLastEdit(null);
        setNotice('直前の変更を戻しました');
      }}>変更を戻す</button>}
    <span className="text-sm text-muted-foreground" role="status">{notice}</span>
    {workNotice && <span aria-live="polite" className="w-full text-sm" data-draft-work>{workNotice}</span>}
    <details className="w-full text-sm" onToggle={event => {
      if (event.currentTarget.open) void readHistory(work?.proposal, model, work?.room).then(value => {
        setHistoryError(''); setRows(value);
      }).catch(() => setHistoryError('会話履歴を読めませんでした'));
    }}>
      <summary className="cursor-pointer">会話履歴</summary>
      {historyError || (rows.length ? rows.map((row, i) => <div className="my-2 whitespace-pre-wrap break-words" key={i}>
        <time>{new Date(row.at * 1000).toLocaleTimeString('ja-JP')}</time>　{({user:'みきさん', assistant:'ダン', work:'頼んだ作業', result:'作業結果', edit:'本文の変更'} as Record<string,string>)[row.kind]}　
        {row.text || row.message}
        {row.before !== undefined && row.before !== row.after && <details><summary>変更前の本文</summary>{row.before}</details>}
        {row.after !== undefined && row.before !== row.after && <details><summary>変更後の本文</summary>{row.after}</details>}
        {row.attachments?.map(f => <a className="block underline" key={f.url} href={f.url}>{f.name}</a>)}
      </div>) : '記録はまだありません')}
    </details>
    {notice.includes('ログイン') && <a className="text-sm underline"
      href={'/login?redirect=' + encodeURIComponent(window.location.pathname + window.location.search)}>ログイン</a>}
  </div>;
}
