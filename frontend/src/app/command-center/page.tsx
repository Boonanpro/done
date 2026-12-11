'use client';

import Link from 'next/link';
import { Phone } from 'lucide-react';
import { useQuery } from '@tanstack/react-query';
import { api } from '@/lib/api-client';
import { ProjectChatPanel } from '@/components/layout/project-chat-panel';

export default function CommandCenterPage() {
  const projects = useQuery({ queryKey: ['projects'], queryFn: () => api.projects.list() });
  const hub = projects.data?.projects.find(p => p.metadata?.role === 'command_center');
  return <div className="flex h-full min-h-0 flex-col bg-background">
    <header className="shrink-0 border-b border-border/60 bg-muted/20 px-5 pb-5 pt-16 md:px-8 md:pt-6">
      <div className="flex items-center justify-between gap-4">
        <h1 className="text-3xl font-semibold tracking-tight">Done</h1>
        <Link href="/call" className="inline-flex items-center gap-2 rounded-full border border-border px-4 py-2 text-sm hover:bg-accent">
          <Phone aria-hidden="true" className="size-4" />通話画面を開く
        </Link>
      </div>
      <p className="mt-2 text-sm text-muted-foreground">プロジェクトの確認も、ちょっとした頼みごとも。</p>
    </header>
    <section aria-label="Doneとの会話" className="min-h-0 min-w-0 flex-1">
      {hub ? <ProjectChatPanel projectId={hub.id} commandCenter /> : <p className="p-8 text-sm text-muted-foreground">{projects.isError ? 'Doneを取得できませんでした。ページを再読み込みしてください。' : projects.isLoading ? '読み込み中…' : 'Doneがまだ設定されていません。'}</p>}
    </section>
  </div>;
}
