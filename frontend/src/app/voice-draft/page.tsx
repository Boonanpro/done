'use client';

import { Suspense, useState } from 'react';
import { useSearchParams } from 'next/navigation';
import type { DraftFile } from '@/components/voice/draft-work';
import { useStageDraft } from '@/components/voice/stage-message-editor';
import { DraftVoiceControls, MicrophoneCheck } from '@/components/voice/draft-voice-controls';
import { draftVoiceNames, type DraftVoice } from '@/components/voice/draft-voice-tools';

const sample = '中村さん、動画のご確認ありがとうございます。\n次の打ち合わせは木曜日の午後を予定しています。\nご都合をお聞かせください。';
function Sample({ model }: { model: DraftVoice }) {
  const [body, setBody] = useState(sample);
  const [to, setTo] = useState('practice@example.invalid');
  const [subject, setSubject] = useState('動画の打ち合わせ');
  const [files, setFiles] = useState<DraftFile[]>([]);
  return <section className="min-w-0 space-y-4 rounded-xl border bg-card p-5">
    <h2 className="text-lg font-semibold">{draftVoiceNames[model]}</h2>
    <p className="break-all text-sm">宛先　<span data-to>{to}</span></p>
    <p className="text-sm">件名　<span data-subject>{subject}</span></p>
    {files.map(f => <a className="block text-sm underline" key={f.url} href={f.url} target="_blank" rel="noreferrer">{f.name}</a>)}
    <textarea aria-label={draftVoiceNames[model] + ' の練習用下書き'} value={body}
      onChange={e => setBody(e.target.value)} rows={6}
      className="w-full resize-y rounded-md border bg-background p-3 text-base leading-7" />
    <DraftVoiceControls body={body} onEdit={setBody} model={model} work={{ to, subject, finished: (result, text) => {
      setBody(text);
      if (result.to !== null) setTo(result.to);
      if (result.subject !== null) setSubject(result.subject);
      setFiles(previous => [...previous, ...result.attachments]);
    } }} />
  </section>;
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
  const id = useSearchParams().get('proposal');
  if (id) return <ProposalDraft key={id} id={id} />;
  return <main className="mx-auto max-w-4xl space-y-6 p-5 pb-24 pt-10 sm:p-10">
    <header className="space-y-2">
      <h1 className="text-2xl font-semibold">声で下書きを直す</h1>
      <p className="leading-7 text-muted-foreground">「撮影の持ち物リストを作って添付して。カメラと三脚を入れて」と話してみてください。本文は手でも直せます。練習では架空の予定・メール・資料を使います。</p>
    </header>
    <MicrophoneCheck />
    <div className="grid gap-5 md:grid-cols-2"><Sample model="live" /><Sample model="gemini" /></div>
  </main>;
}

export default function VoiceDraftComparison() {
  // html/body はアプリ全体で overflow:hidden なので、この画面は自分でスクロールする枠を持つ
  return <div className="h-dvh overflow-y-auto overscroll-contain [-webkit-overflow-scrolling:touch]">
    <Suspense><VoiceDraftContent /></Suspense>
  </div>;
}
