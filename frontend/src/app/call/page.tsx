'use client';

import { useQuery } from '@tanstack/react-query';
import { Phone, PhoneOff } from 'lucide-react';

import { useCall } from '@/components/voice/call-provider';
import { api } from '@/lib/api-client';

export default function CallPage() {
  const call = useCall();
  const projects = useQuery({
    queryKey: ['projects'],
    queryFn: () => api.projects.list(),
  });
  const room = projects.data?.projects.find(project => project.metadata?.role === 'command_center')?.room_id;
  const active = Boolean(call.room);
  const loading = !active && !room && (projects.isPending || projects.isFetching);
  const unavailable = !active && !loading && !room;

  function toggleCall() {
    if (active) call.end();
    else if (room) call.start(room, { followRoomFocus: false, stageWidthClass: 'w-[720px] max-sm:bottom-24' });
    else void projects.refetch();
  }

  const label = active ? '通話を終了' : loading ? '準備中…' : unavailable ? 'もう一度読み込む' : 'ダンに電話する';
  const Icon = active ? PhoneOff : Phone;
  return (
    <main aria-label="ダンとの通話" className="relative grid h-dvh place-items-center bg-background text-foreground">
      <div className={active ? 'absolute bottom-4 left-4 z-[60] max-sm:bottom-5' : 'flex flex-col items-center gap-4 p-4'}>
        {unavailable && <p role="status" className="text-sm text-muted-foreground">
          {projects.isError ? '通話先を読み込めませんでした。' : '通話先が見つかりません。'}
        </p>}
        <button type="button" disabled={loading} onClick={toggleCall}
          className={`inline-flex items-center justify-center gap-3 rounded-full px-7 py-4 text-lg font-semibold shadow-md transition focus-visible:outline-2 focus-visible:outline-offset-4 disabled:opacity-50 ${active ? 'bg-red-700 text-white hover:bg-red-800' : 'bg-emerald-300 text-emerald-950 hover:bg-emerald-200'}`}>
          <Icon aria-hidden="true" className="size-6" />{label}
        </button>
      </div>
    </main>
  );
}
