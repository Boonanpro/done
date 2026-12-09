'use client';

import { useState } from 'react';
import { DraftVoiceControls } from '@/components/voice/draft-voice-controls';
import { draftVoiceNames, type DraftVoice } from '@/components/voice/draft-voice-tools';

const sample = '中村さん、動画のご確認ありがとうございます。\n次の打ち合わせは木曜日の午後を予定しています。\nご都合をお聞かせください。';
function Sample({ model }: { model: DraftVoice }) {
  const [body, setBody] = useState(sample);
  return <section className="min-w-0 space-y-4 rounded-xl border bg-card p-5">
    <h2 className="text-lg font-semibold">{draftVoiceNames[model]}</h2>
    <textarea aria-label={draftVoiceNames[model] + ' の練習用下書き'} value={body}
      onChange={e => setBody(e.target.value)} rows={6}
      className="w-full resize-y rounded-md border bg-background p-3 text-base leading-7" />
    <DraftVoiceControls body={body} onEdit={setBody} model={model} />
  </section>;
}
export default function VoiceDraftComparison() {
  return <main className="mx-auto max-w-4xl space-y-6 p-5 pt-10 sm:p-10">
    <header className="space-y-2">
      <h1 className="text-2xl font-semibold">声で下書きを直す</h1>
      <p className="leading-7 text-muted-foreground">同じ練習用の文面です。「木曜日の午後を金曜日の午前に変えて」と話してみてください。片方の音声を終了すると、もう片方も試せます。</p>
    </header>
    <div className="grid gap-5 md:grid-cols-2"><Sample model="live" /><Sample model="gemini" /></div>
  </main>;
}
