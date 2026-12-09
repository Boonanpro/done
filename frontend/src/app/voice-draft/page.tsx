'use client';

import { Suspense, useEffect, useState } from 'react';
import { useSearchParams } from 'next/navigation';
import { useStageDraft } from '@/components/voice/stage-message-editor';
import { DraftVoiceControls, MicrophoneCheck } from '@/components/voice/draft-voice-controls';
import { historyHeaders } from '@/components/voice/draft-history';

type PendingDraft = { id: string; title: string; content: string };
function DraftList() {
  const [drafts, setDrafts] = useState<PendingDraft[]>([]);
  const [notice, setNotice] = useState('読み込み中…');
  useEffect(() => {
    const abort = new AbortController();
    void fetch('/api/v1/chat/proposals?status=pending&types=outbound&limit=50', {
      headers: historyHeaders(), cache: 'no-store', signal: abort.signal,
    }).then(async r => {
      if (!r.ok) throw new Error('送信案を読めませんでした');
      const data = await r.json();
      setDrafts(data.proposals); setNotice(data.proposals.length ? '' : '未送信の送信案はありません。');
    }).catch(e => { if (!abort.signal.aborted) setNotice(e.message); });
    return () => abort.abort();
  }, []);
  return <main className="mx-auto max-w-2xl space-y-4 p-5">
    <h1 className="text-xl font-semibold">声で下書きを直す</h1>
    <p>送信案を選んでください。新しい依頼は、その部屋の通話から頼めます。</p>
    {notice && <p>{notice}</p>}
    {drafts.map(draft => <a key={draft.id} href={'/voice-draft?proposal=' + encodeURIComponent(draft.id)}
      className="block rounded-lg border p-4"><strong>{draft.title}</strong><p className="line-clamp-2">{draft.content}</p></a>)}
  </main>;
}
function ProposalDraft({ id }: { id: string }) {
  const { current, editor } = useStageDraft({ proposal_id: id, status: 'pending', channel: '', to: '', body: '' }, true);
  return <main className="mx-auto max-w-2xl space-y-4 p-5 pb-24">
    <h1 className="text-xl font-semibold">{current.to_name || current.to || '送信案'}の本文を声で直す</h1>
    <MicrophoneCheck />
    {editor || <p>この送信案の編集は終了しました。</p>}
  </main>;
}

function VoiceDraftContent() {
  const query = useSearchParams();
  const id = query.get('proposal');
  const room = query.get('room');
  const [proposal, setProposal] = useState('');
  if (room && !id) return <main className="mx-auto max-w-2xl space-y-4 p-5">
    <h1 className="text-xl font-semibold">この部屋で通話</h1>
    <DraftVoiceControls key={room} body="" onEdit={() => {}} model={query.get('model') === 'gemini' ? 'gemini' : undefined}
      work={{room, finished: result => { if (result.saved) setProposal(result.saved.id); }}} />
    {proposal && <ProposalDraft id={proposal} />}
  </main>;
  if (id) return <ProposalDraft key={id} id={id} />;
  return <DraftList />;
}

export default function VoiceDraftComparison() {
  // html/body はアプリ全体で overflow:hidden なので、この画面は自分でスクロールする枠を持つ
  return <div className="h-dvh overflow-y-auto overscroll-contain [-webkit-overflow-scrolling:touch]">
    <Suspense><VoiceDraftContent /></Suspense>
  </div>;
}
