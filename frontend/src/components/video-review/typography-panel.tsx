'use client';

import { useState } from 'react';

export type EditableTypography = {
  template: string;
  values: string[];
  labels?: string[];
  starts?: number[];
  ends?: number[];
};

type Props = {
  room: string;
  content: string;
  clip: string;
  asset: string;
  spec: EditableTypography;
  sourceStart: number;
  sourceEnd: number;
  locked: boolean;
  onSaved: () => void | Promise<void>;
};

export function TypographyPanel({ room, content, clip, asset, spec, sourceStart, sourceEnd, locked, onSaved }: Props) {
  const [values, setValues] = useState([...spec.values]);
  const [busy, setBusy] = useState(false);
  const [status, setStatus] = useState('');
  const fields = spec.values.map((text, i) => ({ text, i, start: spec.starts?.[i], end: spec.ends?.[i] }))
    .filter(f => f.start === undefined || f.end === undefined || (f.start < sourceEnd && f.end > sourceStart))
    .sort((a, b) => (a.start ?? 0) - (b.start ?? 0));
  async function save() {
    setBusy(true);
    setStatus('文字を反映しています…');
    try {
      const r = await fetch('/api/editor-typography', {
        method: 'POST', headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ room, content, clip, asset, original: spec.values, values, operation: 'edit' }),
      });
      if (!r.ok) throw Error(r.status === 401 || r.status === 403 ? 'ログインを確認してください' : '文字の変更を受け付けられませんでした');
      const { id } = await r.json();
      for (;;) {
        await new Promise(resolve => setTimeout(resolve, 1800));
        const response = await fetch('/api/editor-typography?id=' + encodeURIComponent(id), { cache: 'no-store' });
        if (!response.ok) throw Error('変更結果を読み込めませんでした');
        const result = await response.json();
        if (result.pending) continue;
        if (!result.ok) throw Error(result.error);
        await onSaved();
        setStatus('反映しました');
        break;
      }
    } catch (err) {
      setStatus(err instanceof Error ? err.message : '変更を反映できませんでした');
    } finally {
      setBusy(false);
    }
  }

  if (!fields.length) return null;
  return <div className="space-y-2 rounded border border-border p-2" data-typography-editor>
    <div className="text-xs font-medium">文字を編集</div>
    {fields.map(({ i, text }) => <label key={i} className="block text-xs">
      {spec.labels?.[i]}
      <textarea aria-label={spec.labels?.[i] || text} rows={1}
        className="block w-full rounded border bg-background p-2" value={values[i]} disabled={busy || locked}
        maxLength={Math.max(300, text.length)} onKeyDown={e => e.stopPropagation()}
        onChange={e => setValues(current => current.map((v, index) => index === i ? e.target.value : v))} />
    </label>)}
    <button type="button" className="rounded border border-border px-2 py-1 text-xs" onClick={() => void save()}
      disabled={busy || locked || values.some(v => !v.trim()) || values.every((v, i) => v === spec.values[i])}>
      文字を反映
    </button>
    {status && <p role="status" className="text-xs">{status}</p>}
  </div>;
}
