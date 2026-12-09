'use client';

import { useEffect, useRef, useState } from 'react';
import { useCall } from './call-provider';
import { draftVoiceNames, editDraft, type DraftVoice } from './draft-voice-tools';
import { connectDraftVoice } from './draft-voice-session';

let microphoneOwner: AbortController | null = null;

export function DraftVoiceControls({ body, onEdit, model, disabled = false }: {
  body: string; onEdit: (body: string) => void; model?: DraftVoice; disabled?: boolean;
}) {
  const [active, setActive] = useState<DraftVoice | null>(null);
  const [notice, setNotice] = useState('');
  const [lastEdit, setLastEdit] = useState<{ before: string; after: string } | null>(null);
  const current = useRef({ body, onEdit, disabled });
  current.current = { body, onEdit, disabled };
  const controller = useRef<AbortController | null>(null);
  const call = useCall();

  function stop(message = '') {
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
      await connectDraftVoice(provider, {
        signal: owner.signal,
        ready: () => { clearTimeout(timer); setNotice('話してください'); },
        failed: fail,
        tool: (name, args) => {
          if (owner.signal.aborted || current.current.disabled) return { error: '編集を終了しました' };
          return editDraft(name, args, current.current.body, value => {
            setLastEdit({ before: current.current.body, after: value });
            current.current.body = value;
            current.current.onEdit(value);
            setNotice('本文を直しました');
          });
        },
      });
    } catch (error) {
      const message = error instanceof Error && error.name === 'NotAllowedError'
        ? 'マイクの使用を許可してください' : error instanceof Error && error.message.includes('ログイン')
          ? error.message : '音声に接続できませんでした。もう一度開始してください';
      fail(message);
    }
  }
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
    {notice.includes('ログイン') && <a className="text-sm underline"
      href={'/login?redirect=' + encodeURIComponent(window.location.pathname + window.location.search)}>ログイン</a>}
  </div>;
}
