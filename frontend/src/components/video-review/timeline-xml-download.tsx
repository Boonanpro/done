'use client';

import { useState } from 'react';
import { Button } from '@/components/ui/button';
import { toast } from 'sonner';
import type { EditSequence } from './video-review-editor';

export function TimelineXmlDownload({ room, content, title, sequence }: {
  room: string; content: string; title?: string; sequence: EditSequence;
}) {
  const [busy, setBusy] = useState(false);
  async function download() {
    setBusy(true);
    try {
      const url = '/api/v1/production-assets/contents/' + encodeURIComponent(content)
        + '/timeline-xml?room_id=' + encodeURIComponent(room);
      const response = await fetch(url, { method: 'POST', credentials: 'include',
        headers: { 'Content-Type': 'application/json' }, body: JSON.stringify(sequence) });
      if (!response.ok) throw Error('タイムラインのXMLを作れませんでした');
      const { xml, notes } = await response.json() as { xml: string; notes: string[] };
      const href = URL.createObjectURL(new Blob([xml], { type: 'application/xml' }));
      const a = document.createElement('a');
      a.href = href;
      a.download = (title || 'タイムライン').replace(/[\\/:*?"<>|]/g, '_') + '.xml';
      document.body.append(a);
      a.click();
      a.remove();
      window.setTimeout(() => URL.revokeObjectURL(href), 30000);
      toast.success('編集用XMLを書き出しました', { description:
        ['別のパソコンで開くときは元の素材も一緒に渡してください。', ...notes].join('。'), duration: 10000 });
    } catch (error) {
      toast.error(error instanceof Error ? error.message : 'XMLの書き出しに失敗しました');
    } finally {
      setBusy(false);
    }
  }
  return <Button type="button" variant="outline" size="sm" disabled={busy || !sequence.tracks?.some(t => t.clips?.length)}
    title="カット・音声・テロップをPremiere ProやDaVinci Resolveに渡します（Final Cut Pro 7 XML）"
    onClick={() => void download()}>{busy ? 'XMLを準備中…' : '編集用XML'}</Button>;
}
