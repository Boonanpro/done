'use client';

import { useEffect, useState } from 'react';
import { Check, Copy, Link2, X } from 'lucide-react';
import { createPortal } from 'react-dom';
import { listenApi } from '@/lib/script-listen-api';
import { cn } from '@/lib/utils';
import { castColor } from './editor-dom';
import { copyText } from './listen-share';

type Line = { text: string; heading: boolean; tag?: boolean; who?: string };
type Script = { title: string; lines: Line[]; cast: string[]; tag: string };

/** Keys that follow the words, so a line added above does not move the place being read (the browser holds on to the
 * same element). */
function keyed(lines: Line[]) {
  const seen = new Map<string, number>();
  return lines.map(line => {
    const n = seen.get(line.text) || 0;
    seen.set(line.text, n + 1);
    return { ...line, key: `${n}:${line.text}` };
  });
}

export function Reader({ docId }: { docId: string }) {
  const [script, setScript] = useState<Script | null>(null);
  const [notice, setNotice] = useState('');
  const [retry, setRetry] = useState(0);
  useEffect(() => {
    let live = true, running = false, tag = '';
    let controller: AbortController | undefined;
    // The server holds each request until the script changes, so an edit shows at once.
    const follow = async () => {
      if (running) return;
      running = true;
      while (live && !document.hidden) {
        const mine = controller = new AbortController();
        const timeout = window.setTimeout(() => mine.abort(), 40000);
        let pause = 0;
        try {
          const response = await fetch(`/api/v1/script-listen/reader/${encodeURIComponent(docId)}?since=${tag}`, {
            cache: 'no-store', credentials: 'omit', signal: mine.signal,
          });
          if (response.status === 404) {
            tag = ''; pause = 15000;
            if (live) { setScript(null); setNotice('この台本は共有されていません。'); }
          } else {
            if (!response.ok) throw new Error();
            const data: Script = await response.json();
            if (live) {
              if (data.tag !== tag) setScript(data);
              setNotice('');
            }
            tag = data.tag;
            pause = 200;
          }
        } catch {
          pause = 3000;
          if (live && !document.hidden) setNotice('台本を更新できませんでした。');
        } finally { window.clearTimeout(timeout); }
        await new Promise(done => window.setTimeout(done, pause));
      }
      running = false;
    };
    const seen = () => { if (document.hidden) controller?.abort(); else void follow(); };
    void follow();
    document.addEventListener('visibilitychange', seen);
    return () => {
      live = false;
      controller?.abort();
      document.removeEventListener('visibilitychange', seen);
    };
  }, [docId, retry]);
  return (
    <main data-testid="script-reader" className="theme-light h-dvh overflow-y-auto bg-[#faf8f4] text-stone-900 [overflow-wrap:anywhere]">
      <div className="mx-auto max-w-3xl px-5 pt-5 pb-24 sm:px-10 sm:pt-10">
        <div className="flex items-center gap-2 text-sm font-medium text-stone-600">台本室
          <span className="rounded-full bg-stone-200/70 px-2 py-0.5 text-xs">閲覧のみ</span>
        </div>
        {notice && <div role="status" className="my-5 text-sm">{notice}
          <button className="ml-1 py-2 underline" onClick={() => setRetry(n => n + 1)}>再読み込み</button>
        </div>}
        {!script && !notice && <p className="mt-6">台本を読んでいます…</p>}
        {script && <>
          <h1 className="mt-3 mb-6 border-b border-stone-300 pb-5 text-xl leading-relaxed font-bold">{script.title}</h1>
          <article className="text-[17px] leading-[1.85] whitespace-pre-wrap sm:text-lg">
            {keyed(script.lines).map(({ key, text, heading, tag, who }, i) => {
              const color = who ? castColor(script.cast, who) : null;
              if (heading) return <h2 data-para={i} key={key} className="mt-8 mb-3 border-l-4 border-stone-400 pl-3 text-lg font-bold">{text}</h2>;
              if (tag) return <p data-para={i} data-who={who} key={key} className={cn('mt-6 mb-1 w-fit rounded-md px-2 py-0.5 text-sm font-bold', color?.chip)}>{who}</p>;
              return <p data-para={i} data-who={who} key={key} className={cn('py-1.5', color ? ['border-l-4 pl-3', color.bar, color.text] : 'text-stone-600')}>{text}</p>;
            })}
          </article>
        </>}
      </div>
    </main>
  );
}

export function ReaderLink({ docId, shared }: { docId: string; shared: boolean }) {
  const [open, setOpen] = useState(false);
  const [enabled, setEnabled] = useState(shared);
  const [busy, setBusy] = useState(false);
  const [copied, setCopied] = useState(false);
  const [error, setError] = useState('');
  const url = '/script-listen?doc=' + encodeURIComponent(docId);
  const change = async (allow: boolean) => {
    setBusy(true); setError(''); setCopied(false);
    try {
      const result = await listenApi.setReader(docId, allow);
      setEnabled(result.enabled);
      if (result.enabled) setCopied(await copyText(window.location.origin + url));
    } catch { setError('共有の設定を変更できませんでした。'); }
    finally { setBusy(false); }
  };
  return <>
    <button type="button" data-testid="reader-link" className="flex shrink-0 items-center gap-1 rounded-md border border-stone-300 bg-white px-2 py-1 text-xs text-stone-700"
      onMouseDown={e => e.preventDefault()} onClick={() => { setOpen(true); setError(''); setCopied(false); }}>
      <Link2 className="size-3.5" />閲覧リンク
    </button>
    {open && createPortal(
      <div className="fixed inset-0 z-[210] grid place-items-center bg-black/30 p-4" onClick={() => !busy && setOpen(false)}>
        <section role="dialog" aria-modal="true" aria-label="台本室の閲覧リンク" onClick={e => e.stopPropagation()}
          className="theme-light w-full max-w-sm rounded-xl bg-white p-5 text-sm text-stone-800 shadow-xl">
          <div className="flex items-center justify-between">
            <h2 className="text-base font-semibold">台本室の閲覧リンク</h2>
            <button type="button" aria-label="閉じる" className="p-2" disabled={busy} onClick={() => setOpen(false)}><X size={18}/></button>
          </div>
          <p className="my-3 leading-6">リンクを知っている人は、ログインせずにこの台本の確定した本文を読めます。コメントや提案は見えず、編集もできません。</p>
          {enabled && <input readOnly aria-label="閲覧用URL" value={window.location.origin + url}
            onFocus={e => e.currentTarget.select()} className="mb-3 w-full rounded border border-stone-300 p-2 text-base" />}
          <button type="button" disabled={busy} onClick={() => enabled ? void copyText(window.location.origin + url).then(setCopied) : void change(true)}
            className="flex w-full items-center justify-center gap-2 rounded-lg bg-stone-800 py-3 font-medium text-white">
            {copied ? <Check size={16}/> : <Copy size={16}/>}
            {busy ? '変更しています…' : copied ? 'コピーしました' : enabled ? 'リンクをコピー' : '閲覧を許可してリンクをコピー'}
          </button>
          {enabled && <button type="button" disabled={busy} onClick={() => void change(false)} className="mt-2 w-full py-2 text-red-700">閲覧の共有を停止</button>}
          {error && <p role="alert" className="mt-3 text-red-700">{error}</p>}
        </section>
      </div>, document.body)}
  </>;
}
