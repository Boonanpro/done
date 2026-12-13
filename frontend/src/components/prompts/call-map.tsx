'use client';

import { useState } from 'react';
import { architectureTrace } from './architecture-trace';
import type { Turn } from './development-board';
import comparison from './call-comparison.json';
import { NODES } from './architecture';

export function callTrace(turn?: Turn) {
  const events = turn?.decisions || [];
  const last = [...events].reverse().find((e) => e.node === 'router' || e.node === 'shortcut') || events.at(-1);
  const label = last
    ? last.route + (last.probability == null ? '' : ' ' + Math.round(last.probability * 100) + '%')
    : '';
  const sequence = events.filter((e, i) => i === 0 || events[i - 1].node !== e.node).map((e) => e.node);
  const steps = ['voice', ...sequence].map((node) => ({ node, at: '', detail: '', label: '' }));
  return { trace: architectureTrace(steps, steps.length - 1), label, last };
}

export function CallHeader({
  turns,
  pinned,
  pin,
  full,
  toggle,
}: {
  turns: Turn[];
  pinned: number | null;
  pin: (n: number | null) => void;
  full: boolean;
  toggle: () => void;
}) {
  const [compare, setCompare] = useState(false);
  const turn = pinned === null ? turns[0] : turns.find((t) => t.turn === pinned);
  const { last, label, trace } = callTrace(turn);
  return (
    <div className="shrink-0 rounded-lg border border-stone-200 bg-white px-3 py-2 text-sm text-stone-900">
      <div className="flex flex-wrap items-center gap-x-3 gap-y-1">
        <strong className="text-teal-900">会話の流れ</strong>
        <select
          aria-label="表示する発言"
          className="max-w-[36%] rounded border px-2 py-1 text-xs"
          value={pinned ?? ''}
          onChange={(e) => pin(e.target.value === '' ? null : Number(e.target.value))}
        >
          <option value="">最新の発言を追う</option>
          {turns.map((t) => (
            <option key={t.turn} value={t.turn}>
              {t.words.slice(0, 36)}
            </option>
          ))}
        </select>
        <button
          type="button"
          className="ml-auto text-xs font-semibold text-teal-900 underline"
          onClick={() => setCompare(!compare)}
        >
          {compare ? '比較を閉じる' : '1本道と比べる'}
        </button>
        <button type="button" className="rounded border px-2 py-1 text-xs" onClick={toggle}>
          {full ? '通話に戻る' : '構成図全体'}
        </button>
      </div>
      {compare && (
        <div className="mt-2 max-h-36 overflow-y-auto rounded-md bg-stone-100 p-2 text-xs">
          <table className="w-full text-left tabular-nums">
            <thead>
              <tr>
                <th>11月26日〜12月13日</th>
                <th>漏れ</th>
                <th>重複候補</th>
              </tr>
            </thead>
            <tbody>
              <tr>
                <td>今の振り分け</td>
                <td>{comparison.current.missed}件</td>
                <td>{comparison.current.repeated}件</td>
              </tr>
              <tr>
                <td>発言ごとに振り分ける</td>
                <td>{comparison.single.missed}件</td>
                <td>{comparison.single.repeated}件</td>
              </tr>
            </tbody>
          </table>
          <p className="mt-1 text-stone-600">
            通話{comparison.calls}回のうち{comparison.spoken}回に残る{comparison.utterances}
            発言を使用。今の方式は当時の振り分け時刻と現在の近道から推定しました。{comparison.requests}
            件の頼みで、想定した行き先が一度も選ばれなければ漏れ、2回目以降は重複候補。追加の指示も含みます。実際の作業は開始していません。
          </p>
        </div>
      )}
      <p className="mt-1 max-h-14 overflow-y-auto break-words font-medium" title={turn?.words}>
        {turn?.words || (pinned === null ? '発言を待っています' : 'この発言は表示期間を過ぎました')}
      </p>
      {turn && (
        <div className="mt-1 flex flex-wrap items-center gap-x-2 text-xs leading-5">
          <b className="text-teal-800">{NODES.find((n) => n.id === trace.current)?.name}</b>
          {last && (
            <>
              <span className="rounded bg-teal-50 px-1.5 font-bold text-teal-900">
                {last.preliminary ? '候補 · ' : ''}
                {label}
              </span>
              <span className="text-stone-700">{last.reason}</span>
            </>
          )}
        </div>
      )}
    </div>
  );
}
