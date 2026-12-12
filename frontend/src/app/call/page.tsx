'use client';

import { useQuery } from '@tanstack/react-query';
import { Phone, PhoneOff, MessagesSquare } from 'lucide-react';
import Link from 'next/link';
import { useCall } from '@/components/voice/call-provider';
import { CallWork } from '@/components/voice/call-work';
import { api } from '@/lib/api-client';

export default function CallPage() {
  const call = useCall();
  const projects = useQuery({ queryKey: ['projects'], queryFn: () => api.projects.list() });
  const room = call.room || projects.data?.projects.find(p => p.metadata?.role === 'command_center')?.room_id;
  const active = Boolean(call.room);
  const loading = !room && (projects.isPending || projects.isFetching);
  const Icon = active ? PhoneOff : Phone;
  return (
    <main aria-label="ダンとの通話" className="flex h-dvh flex-col bg-background text-foreground">
      <header className="flex h-16 shrink-0 items-center justify-between border-b border-border px-4 sm:px-6">
        <Link href="/command-center" className="flex items-center gap-2 text-sm font-medium hover:text-primary">
          <MessagesSquare className="size-5" /><span className="max-sm:sr-only">チャット</span>
        </Link>
        <button type="button" disabled={loading}
          onClick={() => active ? call.end() : room ? call.start(room, { followRoomFocus:false }) : void projects.refetch()}
          className={`inline-flex items-center gap-2 rounded-full px-5 py-3 text-sm font-semibold shadow-sm disabled:opacity-50 ${active ? 'bg-red-700 text-white hover:bg-red-800 max-sm:px-3' : 'bg-emerald-300 text-emerald-950 hover:bg-emerald-200'}`}>
          <Icon aria-hidden className="size-4" />
          <span className={active ? 'max-sm:sr-only' : ''}>{active ? '通話を終了' : loading ? '準備中…' : room ? 'ダンに電話する' : 'もう一度読み込む'}</span>
        </button>
      </header>
      {room ? <CallWork key={room} roomId={room} active={active} /> :
        !loading && <p className="m-auto">通話先を読み込めませんでした。</p>}
    </main>
  );
}
