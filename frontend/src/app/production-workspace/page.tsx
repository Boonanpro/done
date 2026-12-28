'use client';

import { Suspense, useEffect, useState } from 'react';
import { useSearchParams } from 'next/navigation';

import { NewBuildNotice } from '@/components/layout/new-build-notice';
import { LiveEditorHost } from '@/components/production/live-editor-host';
import { EditorSplash, ProductionStudio } from '@/components/production/editor-dan-chat';

import { inLiveFrame } from '@/lib/editor-live';

import { appIntentUrl } from './open-in-app';

function ProductionWorkspaceInner() {
  const params = useSearchParams();
  const roomId = params.get('room_id') || '';
  // Android の Chrome なら、ダンのアプリの中（帯の無い全画面）で開き直す。移る間はエディターを読み込まない。
  const [toApp, setToApp] = useState<string | null | undefined>(undefined);
  useEffect(() => {
    const target = inLiveFrame() ? null : appIntentUrl(window.location.href);
    setToApp(target);
    if (target) window.location.replace(target);
  }, []);

  if (!roomId) {
    return (
      <div className="flex min-h-screen items-center justify-center bg-background p-6 text-sm text-muted-foreground">
        room_id が必要です。
      </div>
    );
  }

  if (toApp === undefined || toApp) return <EditorSplash />;

  // 通話の画面の中に出しているエディターは、外の通話の画面が持っているので自分では替えない
  if (params.get('call') === '1') {
    return (
      <>
        <ProductionStudio roomId={roomId} />
        <NewBuildNotice manualOnly />
      </>
    );
  }
  return <LiveEditorHost><ProductionStudio roomId={roomId} /></LiveEditorHost>;
}

export default function ProductionWorkspacePage() {
  return (
    <Suspense fallback={<EditorSplash />}>
      <ProductionWorkspaceInner />
    </Suspense>
  );
}
