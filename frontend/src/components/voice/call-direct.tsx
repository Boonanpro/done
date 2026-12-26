'use client';

import dynamic from 'next/dynamic';
import { ArrowLeft, Workflow, X } from 'lucide-react';
import { useCallback, useEffect, useRef, useState } from 'react';
import type { CallEditorCommand } from '../video-review/use-call-editor';
import { stageHeaders } from './voice-stage';

const PromptsScreen = dynamic(()=>import('../prompts/prompts-screen').then(m=>m.PromptsScreen),{ssr:false});
type Row = { id: string; cells: string[]; start: number; end: number; caption: boolean; label: string; image?: string; video?: boolean };
export type Direct = {
  underlay?: Direct;
  room?: string;      // the room of the work, when it is not the call's own
  gallery?: boolean;  // pictures to look at, large
  offer?: boolean;    // things to open
  rev: string;
  kind: 'table' | 'video' | 'choices' | 'flow';
  title: string;
  selected?: string;
  rows: Row[];
  id?: string;
  editor_rev?: string;
  at?: number;
  playing?: boolean;
  duration: number;
  columns: string[];
  filter?: string;
  sort?: string;
  note?: string;
  notice?: string;
  pending?: { message: string };
};
type Props = { covered?: boolean; view: Direct; room: string; session: string };
type Focus = { flow_turn?:number|null; prompt?:string; selected: string; at: number; playing: boolean; content_id?: string; editor_rev?: string };

function useFocus({ view, room, session, covered }: Props, focus: Focus | null) {
  const [offline, setOffline] = useState(false);
  const current = useRef<Focus | null>(null);
  const index = useRef(0);
  const publish = useRef<() => void>(() => {});
  useEffect(() => {
    if (covered) {
      publish.current = () => {};
      return;
    }
    let stopped = false;
    function report(visible: boolean) {
      const order = ++index.current;
      const state = current.current;
      void fetch('/api/v1/voicelog/live/backend/stage/' + encodeURIComponent(room) + '/focus', {
        method: 'POST',
        headers: { ...stageHeaders(), 'Content-Type': 'application/json' },
        body: JSON.stringify({
          session_id: session,
          rev: view.rev,
          index: order,
          playing: false,
          ...state,
          visible: visible && !!state && !document.hidden,
        }),
      })
        .then(async (r) => r.ok && (await r.json()).accepted)
        .catch(() => false)
        .then((ok) => {
          if (!stopped && order === index.current) setOffline(!ok);
        });
    }
    const send = () => report(true);
    publish.current = send;
    document.addEventListener('visibilitychange', send);
    // The editor sends its own heartbeat. Never renew a frozen frame's selection.
    const timer = view.kind === 'video' ? undefined : setInterval(send, 2000);
    return () => {
      clearInterval(timer);
      document.removeEventListener('visibilitychange', send);
      stopped = true;
      report(false);
    };
  }, [view.rev, view.kind, room, session, covered]);
  useEffect(() => {
    current.current = focus;
    publish.current();
  }, [view.rev, focus, covered]);
  return offline;
}

function CallVideo(props: Props) {
  const { view } = props;
  const room = view.room || props.room;
  const frame = useRef<HTMLIFrameElement>(null);
  const [state, setState] = useState<{ rev: string; focus: Focus } | null>(null);
  const offline = useFocus(props, state?.rev === view.rev ? state.focus : null);
  const params = new URLSearchParams({ room_id: room, content_id: view.id!, app: '0', call: '1' });
  useEffect(() => {
    const command: CallEditorCommand = {
      type: 'call-editor-command',
      room,
      content: view.id!,
      rev: view.rev,
      editorRev: view.editor_rev,
      at: view.at || 0,
      playing: !!view.playing,
      selected: view.selected || '',
      ids: view.rows.map((row) => row.id),
    };
    const send = () => frame.current?.contentWindow?.postMessage(command, location.origin);
    function receive(event: MessageEvent) {
      const data = event.data;
      if (
        event.origin !== location.origin ||
        event.source !== frame.current?.contentWindow ||
        data?.room !== room ||
        data.content !== view.id
      )
        return;
      if (data.type === 'call-editor-ready') {
        send();
        return;
      }
      if (data.rev !== view.rev) return;
      if (data.type === 'call-editor-closed') setState(null);
      if (data.type === 'call-editor-focus') {
        setState(
          data.ready
            ? {
                rev: view.rev,
                focus: {
                  content_id: view.id,
                  editor_rev: data.editorRev,
                  selected: data.selected,
                  at: data.at,
                  playing: data.playing,
                },
              }
            : null,
        );
      }
    }
    window.addEventListener('message', receive);
    send();
    return () => window.removeEventListener('message', receive);
  }, [room, view]);
  return (
    <article data-direct="video" className="flex min-h-0 flex-1 flex-col">
      {offline ? (
        <p role="alert">編集位置を通話に伝えられません。作品を開き直してください。</p>
      ) : (
        view.notice &&
        state?.rev === view.rev && (
          <p className="px-3 py-1 text-sm text-emerald-600" role="status">
            {view.notice}
          </p>
        )
      )}
      <iframe
        ref={frame}
        className="min-h-0 w-full flex-1 border-0"
        title={view.title}
        src={'/production-workspace?' + params}
        allow="fullscreen; autoplay"
      />
    </article>
  );
}

function CallMap(props: Props) {
  const [place, go] = useState<{place:string;id?:string}>({place:''});
  const [focus,setFocus]=useState<Focus|null>(null);
  const offline=useFocus(props, focus);
  const report=useCallback((selected:string,flow_turn:number|null,prompt:string,visible:boolean)=>{
    if (!visible) { setFocus(null); return; }
    setFocus({selected:props.view.rows.some(r=>r.id===selected)?selected:'',at:0,playing:false,flow_turn,prompt});
  },[props.view.rows]);
  return <article className="relative min-h-0 w-full flex-1 overflow-hidden bg-stone-50 text-stone-900" aria-label="指示文の地図">
    {offline && <p role="status">通話との接続を確認しています</p>}
    <PromptsScreen liveSession={props.session} onFlowFocus={report} place={place.place} id={place.id || ''} onGo={go} />
  </article>;
}

export function CallMapButton({ room, session, version, opened, compact }: {
  room: string; session: string; version: number; opened: boolean; compact: boolean;
}) {
  const [pending, setPending] = useState(false);
  const [error, setError] = useState('');
  useEffect(() => { setError(''); }, [version]);
  async function toggle() {
    setPending(true);
    setError('');
    try {
      const response = await fetch('/api/v1/voicelog/live/backend/stage/' + encodeURIComponent(room) + '/flow', {
        method: 'POST',
        headers: { ...stageHeaders(), 'Content-Type': 'application/json' },
        body: JSON.stringify({ session_id: session, version, opened: !opened }),
        signal: AbortSignal.timeout(6000),
      });
      if (!response.ok || !(await response.json()).accepted) setError('画面が変わりました。もう一度押してください。');
    } catch {
      setError('通信が途切れました。もう一度押してください。');
    } finally {
      setPending(false);
    }
  }
  const Icon = opened ? X : Workflow;
  return <>
    <button type="button" aria-label="会話の流れ" aria-pressed={opened} disabled={pending}
      title={opened ? '地図を閉じて元の画面に戻る' : '指示文の地図で会話の流れを見る'}
      onClick={toggle}
      className={`fixed z-50 flex items-center justify-center gap-2 rounded-full bg-teal-950 font-medium text-teal-50 ring-1 ring-inset ring-teal-400/60 hover:bg-teal-900 aria-pressed:bg-teal-200 aria-pressed:text-teal-950 disabled:opacity-60 ${
        compact ? 'right-[52px] top-1 size-10' : 'right-[174px] top-2 h-12 px-4 text-sm max-[360px]:left-2 max-[360px]:right-auto max-[360px]:px-2'
      }`}>
      <Icon aria-hidden className="size-5" />
      {!compact && <span>会話の流れ</span>}
    </button>
    {error && <p role="alert" className="fixed inset-x-2 top-16 z-50 rounded bg-red-950 p-2 text-sm text-white">{error}</p>}
  </>;
}

export function CallDirect(props: Props) {
  if (props.view.kind==='flow') return <CallMap {...props}/>;
  if (props.view.gallery || props.view.offer) return <CallGallery {...props} />;
  return props.view.kind === 'video' ? <CallVideo {...props} /> : <CallList {...props} />;
}

/** The server opens what is pressed, exactly as when it is asked for by number; '' goes back one screen. */
async function openPressed(room: string, session: string, rev: string, id: string) {
  const response = await fetch('/api/v1/voicelog/live/backend/stage/' + encodeURIComponent(room) + '/open', {
    method: 'POST',
    headers: { ...stageHeaders(), 'Content-Type': 'application/json' },
    body: JSON.stringify({ session_id: session, rev, id }),
    signal: AbortSignal.timeout(8000),
  });
  if (!response.ok || !(await response.json()).accepted) throw new Error('画面が変わりました。もう一度押してください。');
}

export type Back = { list: boolean; title: string; rev: string };

export function CallBack({ room, session, back }: { room: string; session: string; back: Back }) {
  const [error, setError] = useState('');
  const [going, setGoing] = useState('');
  const name = back.list ? '一覧に戻る' : '前の画面に戻る';
  useEffect(() => { setError(''); setGoing(''); }, [back.rev]);
  // The right end stays free: over the editor the call's own buttons are there.
  return <div className="flex min-h-12 shrink-0 items-center gap-3 bg-black py-0.5 pl-2 pr-28 text-white">
    <button type="button" disabled={going === back.rev} title={back.title}
      className="flex min-h-11 shrink-0 items-center gap-2 rounded-lg px-3 text-sm font-medium ring-1 ring-inset ring-white/30 hover:bg-white/10 disabled:opacity-60"
      onClick={() => {
        setError(''); setGoing(back.rev);
        openPressed(room, session, back.rev, '').catch(() => { setGoing(''); setError('戻れませんでした。もう一度押してください。'); });
      }}>
      <ArrowLeft aria-hidden className="size-4" />{name}
    </button>
    {error ? <p role="alert" className="text-sm">{error}</p> : <span className="truncate text-sm text-white/60">{back.title}</span>}
  </div>;
}

/** A private picture needs the owner's sign-in, so it is fetched, not linked. */
function CallPicture({ src, alt }: { src: string; alt: string }) {
  const [url, setUrl] = useState('');
  const [failed, setFailed] = useState(false);
  useEffect(() => {
    const stop = new AbortController();
    let made = '';
    setFailed(false);
    fetch(src, { headers: stageHeaders(), credentials: 'include', signal: stop.signal })
      .then((r) => { if (!r.ok) throw new Error(); return r.blob(); })
      .then((blob) => { if (stop.signal.aborted) return; made = URL.createObjectURL(blob); setUrl(made); })
      .catch(() => { if (!stop.signal.aborted) setFailed(true); });
    return () => { stop.abort(); if (made) URL.revokeObjectURL(made); };
  }, [src]);
  if (failed) return <span className="flex size-full items-center justify-center p-3 text-sm text-stone-600">絵を読み込めませんでした</span>;
  // eslint-disable-next-line @next/next/no-img-element
  return url ? <img src={url} alt={alt} className="size-full object-contain" /> : <span className="block size-full animate-pulse bg-stone-200" />;
}

function CallGallery(props: Props) {
  const { view, room, session } = props;
  const [opening, setOpening] = useState('');
  const [error, setError] = useState('');
  const [focus] = useState<Focus>({ selected: '', at: 0, playing: false });
  const offline = useFocus(props, focus);
  const press = (id: string) => {
    setOpening(id);
    setError('');
    openPressed(room, session, view.rev, id)
      .catch((e: Error) => setError(e.message.startsWith('画面') ? e.message : '開けませんでした。もう一度押してください。'))
      .finally(() => setOpening(''));
  };
  const number = (i: number) => (
    <span className="inline-flex size-8 shrink-0 items-center justify-center rounded-lg bg-stone-900 text-base font-bold tabular-nums text-white">{i + 1}</span>
  );
  return (
    <article data-direct={view.gallery ? 'gallery' : 'offer'} className="mx-auto flex w-full max-w-7xl flex-col gap-4 p-4 sm:p-6">
      <h2 className="text-balance pr-14 text-lg font-semibold sm:text-xl">{view.title}</h2>
      {offline && <p role="alert">通話との接続を確認しています。</p>}
      {error && <p role="alert">{error}</p>}
      {view.gallery ? (
        <ol className={`grid gap-4 ${view.rows.length > 4 ? 'grid-cols-2 lg:grid-cols-3' : 'grid-cols-1 sm:grid-cols-2'}`}>
          {view.rows.map((row, i) => (
            <li key={row.id}>
              <button type="button" disabled={!!opening} onClick={() => press(row.id)} aria-label={`${i + 1}番 ${row.label} を大きく見る`}
                className="block w-full overflow-hidden rounded-xl bg-white text-left text-stone-900 ring-1 ring-stone-300 hover:ring-2 hover:ring-emerald-600 disabled:opacity-60">
                <span className="block aspect-video bg-stone-100">
                  {row.video
                    ? <video src={row.image} muted playsInline preload="metadata" className="size-full object-contain" />
                    : <CallPicture src={row.image || ''} alt={row.label} />}
                </span>
                <span className="flex items-center gap-3 p-3 text-sm">{number(i)}<span className="line-clamp-2">{row.label}</span></span>
              </button>
            </li>
          ))}
        </ol>
      ) : (
        <ol className="space-y-2">
          {view.rows.map((row, i) => (
            <li key={row.id}>
              <button type="button" disabled={!!opening} onClick={() => press(row.id)}
                className="flex min-h-14 w-full items-center gap-3 rounded-xl bg-white p-3 text-left text-stone-900 ring-1 ring-stone-300 hover:ring-2 hover:ring-emerald-600 disabled:opacity-60">
                {number(i)}
                {row.image && <span className="block aspect-video w-28 shrink-0 overflow-hidden rounded bg-stone-100"><CallPicture src={row.image} alt="" /></span>}
                <span>{row.label}</span>
              </button>
            </li>
          ))}
        </ol>
      )}
    </article>
  );
}

function CallList(props: Props) {
  const { view } = props;
  const [focus, setFocus] = useState<Focus>({ selected: view.selected || '', at: 0, playing: false });
  const { selected } = focus;
  const offline = useFocus(props, focus);
  const chosen = useRef<HTMLButtonElement | null>(null);
  function pick(id: string) {
    setFocus({ selected: id, at: 0, playing: false });
  }
  useEffect(() => {
    chosen.current?.scrollIntoView({ block: 'nearest', inline: 'nearest' });
  }, [selected]);
  const table = view.kind === 'table';
  const label = (i: number) => (
    <span className="inline-flex min-w-8 justify-center rounded-md bg-emerald-500/15 px-1.5 py-1 text-xs font-semibold tabular-nums text-emerald-800 dark:text-emerald-200">
      {i + 1}
    </span>
  );
  return (
    <article data-direct={view.kind} className="mx-auto flex w-full max-w-6xl flex-col gap-4 p-4 sm:p-6">
      <div>
        <div className="mb-1 flex flex-wrap items-center gap-2 text-sm text-muted-foreground">
          <span>{table ? '一覧' : '作品を選択'}</span>
          <span>{view.rows.length}件</span>
          {view.filter && (
            <span className="rounded-md bg-amber-500/15 px-2 py-1 text-amber-800 dark:text-amber-200">
              {view.filter}
            </span>
          )}
          {view.sort && <span>{view.sort}</span>}
        </div>
        <h2 className="text-lg font-semibold sm:text-xl">{view.title}</h2>
      </div>
      {offline && <p role="alert">選択を通話に伝えられません。接続を確認しています。</p>}
      {view.notice && (
        <p role="status" className="text-sm text-emerald-600">
          {view.notice}
        </p>
      )}
      {view.pending && (
        <div className="rounded-xl border border-amber-500 p-3">
          {view.pending.message}
          <p>よければ「この内容で保存して」と言ってください。</p>
        </div>
      )}
      {table ? (
        <>
          <div className="overflow-auto rounded-xl border">
            <table className="w-full text-left text-sm">
              <thead className="bg-muted text-muted-foreground">
                <tr>
                  {['行', ...view.columns].map((h) => (
                    <th key={h} className="whitespace-nowrap px-3 py-3 font-medium">
                      {h}
                    </th>
                  ))}
                </tr>
              </thead>
              <tbody>
                {view.rows.map((row, i) => (
                  <tr
                    key={row.id}
                    aria-selected={row.id === selected}
                    onClick={() => pick(row.id)}
                    className="cursor-pointer border-t hover:bg-muted/50 aria-selected:bg-emerald-500/10"
                  >
                    <td className="p-3">
                      <button ref={selected === row.id ? chosen : null} aria-label={i + 1 + '行目を選択'}>
                        {label(i)}
                      </button>
                    </td>
                    {row.cells.map((v, j) => (
                      <td className="min-w-20 px-3 py-4 tabular-nums" key={j}>
                        {view.columns[j] === '参加リンク'
                          ? v
                            ? 'あり'
                            : 'なし'
                          : view.columns[j].includes('価格') && /^\d+$/.test(v)
                            ? Number(v).toLocaleString('ja-JP') + '円'
                            : v || '—'}
                      </td>
                    ))}
                  </tr>
                ))}
              </tbody>
            </table>
            {!view.rows.length && <p className="p-6 text-center">該当する行はありません</p>}
          </div>
          <p className="text-xs leading-5 text-muted-foreground">{view.note}</p>
        </>
      ) : (
        <div className="max-h-[54vh] space-y-1 overflow-y-auto rounded-xl border p-1.5">
          {view.rows.map((row, i) => (
            <button
              key={row.id}
              ref={selected === row.id ? chosen : null}
              aria-pressed={selected === row.id}
              onClick={() => pick(row.id)}
              className="flex w-full items-center gap-3 rounded-lg p-2 text-left text-sm hover:bg-muted aria-pressed:bg-emerald-500/15 aria-pressed:ring-1 aria-pressed:ring-inset aria-pressed:ring-emerald-500"
            >
              {label(i)}
              <span>{row.label}</span>
            </button>
          ))}
        </div>
      )}
    </article>
  );
}
