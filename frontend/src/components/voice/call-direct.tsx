'use client';

import { useCallback, useEffect, useRef, useState } from 'react';
import { Pause, Play } from 'lucide-react';
import { TimelinePreview } from '@/components/video-review/timeline-preview';
import type { EditSequence, SequenceAsset } from '@/components/video-review/video-review-editor';
import { stageHeaders } from './voice-stage';

type Row = { id: string; cells: string[]; start: number; end: number; caption: boolean; label: string };
export type Direct = {
  rev: string;
  kind: 'table' | 'video' | 'choices';
  title: string;
  selected?: string;
  rows: Row[];
  id?: string;
  sequence: EditSequence;
  assets: SequenceAsset[];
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
function stamp(t: number) {
  return Math.floor(t / 60) + ':' + String(Math.floor(t % 60)).padStart(2, '0');
}

export function CallDirect({ view, room, session }: { view: Direct; room: string; session: string }) {
  const [selected, select] = useState(view.selected || '');
  const [at, seek] = useState(view.at || 0);
  const [playing, play] = useState(!!view.playing);
  const [seekRev, bump] = useState(0);
  const [offline, setOffline] = useState(false);
  const current = useRef({ selected, at, playing });
  const index = useRef(0);
  const activeClip = useRef<HTMLButtonElement | null>(null);
  const chosen = useRef<HTMLButtonElement | null>(null);
  const end = useCallback(() => play(false), []);
  const move = (t: number) => {
    seek(t);
    bump((n) => n + 1);
  };
  function pick(key: string, jump = true) {
    const row = view.rows.find((r) => r.id === key);
    if (!row) return;
    select(key);
    if (view.kind === 'video') {
      play(false);
      if (jump) move(row.start);
    }
  }
  useEffect(() => {
    current.current = { selected, at, playing };
  }, [selected, at, playing]);
  useEffect(() => {
    chosen.current?.scrollIntoView({ block: 'nearest', inline: 'nearest' });
  }, [selected]);
  useEffect(() => {
    let stopped = false;
    const report = (visible: boolean) => {
      const order = ++index.current;
      void fetch('/api/v1/voicelog/stage/' + encodeURIComponent(room) + '/focus', {
        method: 'POST',
        headers: { ...stageHeaders(), 'Content-Type': 'application/json' },
        body: JSON.stringify({
          session_id: session,
          rev: view.rev,
          index: order,
          ...current.current,
          visible: visible && !document.hidden,
        }),
      })
        .then(async (r) => r.ok && (await r.json()).accepted)
        .catch(() => false)
        .then((ok) => {
          if (!stopped && order === index.current) setOffline(!ok);
        });
    };
    function send() {
      report(true);
    }
    send();
    const timer = setInterval(send, playing ? 350 : 2000);
    document.addEventListener('visibilitychange', send);
    return () => {
      clearInterval(timer);
      document.removeEventListener('visibilitychange', send);
      stopped = true;
      report(false);
    };
  }, [view.rev, room, session, selected, playing, seekRev]);
  const video = view.kind === 'video';
  const active = video ? view.rows.findIndex((r) => !r.caption && r.start <= at && at < r.end) : -1;
  useEffect(() => {
    if (!selected) activeClip.current?.scrollIntoView({ block: 'nearest', inline: 'nearest' });
  }, [active, selected]);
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
          <span>{video ? '動画編集' : table ? '一覧' : '作品を選択'}</span>
          <span>
            {view.rows.length}
            {video ? 'クリップ' : '件'}
          </span>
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
        <div className={video ? 'grid gap-4 xl:grid-cols-[minmax(0,1fr)_15rem]' : ''}>
          {video && (
            <div className="min-w-0">
              <div className="aspect-video overflow-hidden rounded-xl bg-black">
                <TimelinePreview
                  sequence={view.sequence}
                  assets={view.assets}
                  currentTime={at}
                  seekRev={seekRev}
                  format={view.sequence.format || '16:9'}
                  playing={playing}
                  onTimeChange={seek}
                  onEnded={end}
                  selectedClipId={selected}
                  onPick={(key) => key && pick(key, false)}
                />
              </div>
              <div className="mt-3 flex items-center gap-3">
                <button
                  className="rounded-full bg-emerald-300 p-2.5 text-emerald-950"
                  aria-label={playing ? '一時停止' : '再生'}
                  onClick={() => play(!playing)}
                >
                  {playing ? <Pause size={17} /> : <Play size={17} />}
                </button>
                <input
                  aria-label="再生位置"
                  type="range"
                  className="min-w-0 flex-1 accent-emerald-500"
                  min={0}
                  max={view.duration}
                  step={0.01}
                  value={at}
                  onChange={(e) => {
                    select('');
                    move(Number(e.target.value));
                  }}
                />
                <span className="text-xs tabular-nums">
                  {stamp(at)} / {stamp(view.duration)}
                </span>
              </div>
            </div>
          )}
          <div className="max-h-[54vh] space-y-1 overflow-y-auto rounded-xl border p-1.5">
            {view.rows.map((row, i) => (
              <button
                key={row.id}
                ref={selected === row.id ? chosen : active === i ? activeClip : null}
                aria-current={active === i}
                aria-pressed={selected === row.id}
                onClick={() => pick(row.id)}
                className="flex w-full items-center gap-3 rounded-lg p-2 text-left text-sm aria-current:bg-muted hover:bg-muted aria-pressed:bg-emerald-500/15 aria-pressed:ring-1 aria-pressed:ring-inset aria-pressed:ring-emerald-500"
              >
                {label(i)}
                <span>
                  {video && (
                    <span className="block text-xs tabular-nums text-muted-foreground">
                      {stamp(row.start)} – {stamp(row.end)} · {row.caption ? '字幕' : '映像'}
                    </span>
                  )}
                  {row.label}
                </span>
              </button>
            ))}
          </div>
        </div>
      )}
    </article>
  );
}
