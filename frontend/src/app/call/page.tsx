'use client';

import { useQuery } from '@tanstack/react-query';
import { Phone, PhoneOff } from 'lucide-react';
import { useCall } from '@/components/voice/call-provider';
import { api } from '@/lib/api-client';
import styles from './call.module.css';

export default function CallPage() {
  const call = useCall();
  const projects = useQuery({ queryKey: ['projects'], queryFn: () => api.projects.list() });
  const room = projects.data?.projects.find(p => p.metadata?.role === 'command_center')?.room_id;
  const active = Boolean(call.room);
  const loading = !room && (projects.isPending || projects.isFetching);
  const Icon = active ? PhoneOff : Phone;
  return (
    <main aria-label="ダンとの通話" className="grid h-dvh place-items-center bg-black">
      <button type="button" disabled={!active && loading}
        onClick={() => active ? call.end() : room ? call.start(room, { followRoomFocus:false }) : void projects.refetch()}
        title={active ? '通話を終了' : undefined}
        className={`${active ? styles.hangup : ''} inline-flex items-center gap-2.5 rounded-full font-medium disabled:opacity-50 ${active ? 'absolute right-4 top-2 bg-red-700 px-5 py-3 text-white hover:bg-red-800' : 'bg-emerald-300 px-7 py-4 text-lg text-emerald-950 hover:bg-emerald-200'}`}>
        <Icon aria-hidden className="size-5" />
        {active ? <span>通話を終了</span> : !loading && !room ? 'もう一度読み込む' : 'ダンに電話する'}
      </button>
    </main>
  );
}
