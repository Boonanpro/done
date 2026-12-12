'use client';

import { CallDirect } from './call-direct';
import { useEffect, useRef, useState } from 'react';
import { useQuery } from '@tanstack/react-query';
import { Check, CircleAlert, Clock3, Headphones, ListChecks, Mail, X } from 'lucide-react';
import ReactMarkdown from 'react-markdown';
import remarkGfm from 'remark-gfm';
import { ConfirmCard, OutboundMessageCard } from '@/components/chat/outbound-message-card';
import { stageHeaders, VoiceStage, type StageState } from './voice-stage';

type Card = { id:string; confirm?:boolean; name?:string; status?:string; sent?:string };
type Work = {
  id:string; title:string; words:string; created:string; updated:string; status:string;
  note:string; result:string; media:string[]; cards:Card[]; approval?:{id:string;summary:string};
};
type Snapshot = { items:Work[]; session?:string; cards_unavailable?:boolean };

function elapsed(item:Work, now:number) {
  const end = ['完了','止まった'].includes(item.status) ? Date.parse(item.updated) : now;
  const seconds = Math.max(0, Math.floor((end - Date.parse(item.created))/1000));
  if (!Number.isFinite(seconds)) return '';
  return seconds < 60 ? seconds+'秒' : Math.floor(seconds/60)+'分'+String(seconds%60).padStart(2,'0')+'秒';
}
function waiting(w:Work) { return ['送信待ち','確認待ち'].includes(w.status); }
function Preview({src, small=false}:{src:string; small?:boolean}) {
  const size = small ? 'size-12 shrink-0 rounded-lg object-cover' : 'max-h-[60vh] w-full rounded-xl object-contain';
  return /\.(mp4|webm|mov)$/i.test(src)
    ? <video className={size} src={src+'#t=0.1'} preload="metadata" muted playsInline controls={!small} />
    : <img src={src} className={size} alt={small ? '' : '作業の結果'} />;
}

function WorkApproval({roomId,item,refresh}:{roomId:string;item:Work;refresh:()=>void}) {
  const [message,setMessage] = useState('');
  const [busy,setBusy] = useState(false);
  const proposal=item.approval;
  if(!proposal) return null;
  async function approve() {
    if(!proposal || busy)return;
    setBusy(true);
    try {
      const path = '/api/v1/voicelog/work/'+encodeURIComponent(roomId)+'/'+encodeURIComponent(item.id)+'/approve';
      const response=await fetch(path,{method:'POST',headers:{...stageHeaders(),'Content-Type':'application/json','X-Dan-Confirmation':'owner-click'},
        body:JSON.stringify({confirmation_id:proposal.id,summary:proposal.summary})});
      setMessage(response.ok ? '承認を受け付けました' : '承認できませんでした。最新の内容を確認してください');
    } catch { setMessage('承認の結果を確認できませんでした'); }
    finally { refresh(); }
  }
  return <div className="rounded-lg border border-amber-500 p-4">
    <p className="whitespace-pre-wrap text-sm">{proposal.summary}</p>
    <button disabled={busy} onClick={approve} className="mt-3 rounded-lg bg-amber-300 px-4 py-2 text-sm font-semibold text-amber-950 disabled:opacity-60">この内容で承認する</button>
    {message && <p role="status">{message}</p>}
  </div>;
}

function Detail({item,roomId,refresh}:{item:Work;roomId:string;refresh:()=>void}) {
  const sent = item.cards.filter(c=>c.status==='sent');
  return <article className="mx-auto w-full max-w-6xl space-y-5 break-words p-5 lg:p-8">
    <h2 className="text-xl font-semibold">{item.title}</h2>
    {item.approval && <WorkApproval key={item.approval.id} item={item} roomId={roomId} refresh={refresh}/>}
    {sent.length > 0 && <table className="w-full text-left text-sm">
      <thead className="text-muted-foreground"><tr><th>宛先</th><th>結果</th><th>送信時刻</th></tr></thead>
      <tbody>{sent.map(c=><tr className="border-t" key={c.id}><td className="py-3">{c.name}</td>
        <td className="text-emerald-600">送信済み</td><td>{c.sent ? new Date(c.sent).toLocaleString('ja-JP',{timeZone:'Asia/Tokyo',month:'numeric',day:'numeric',hour:'2-digit',minute:'2-digit'}) : '記録なし'}</td></tr>)}</tbody>
    </table>}
    {!!item.cards.length && <div className="grid items-start gap-3 [grid-template-columns:repeat(auto-fit,minmax(min(100%,350px),1fr))]">
      {item.cards.map(c=><div key={c.id} className="min-w-0">
        {c.confirm ? <ConfirmCard proposalId={c.id}/> : c.status==='sent'
          ? <details><summary className="cursor-pointer text-sm">{c.name}の本文</summary><OutboundMessageCard proposalId={c.id}/></details>
          : <OutboundMessageCard proposalId={c.id}/>}
      </div>)}
    </div>}
    {item.media.map(src=><Preview key={src} src={src}/>)}
    {item.result ? <div className="overflow-x-auto text-sm leading-7 [&_a]:underline [&_td]:border [&_td]:p-2 [&_th]:border [&_th]:p-2 [&_table]:w-full [&_pre]:whitespace-pre-wrap">
      <ReactMarkdown remarkPlugins={[remarkGfm]} components={{img:()=>null,a:props=><a {...props} target="_blank" rel="noreferrer"/>}}>{item.result}</ReactMarkdown>
    </div> : !item.cards.length && !item.approval && <p className="text-sm leading-7 text-muted-foreground">{item.note || '依頼を確認しています'}</p>}
    {item.words && <div className="border-t pt-4 text-sm leading-6 text-muted-foreground"><p className="mb-2 font-medium">頼んだこと</p>{item.words}</div>}
  </article>;
}

export function CallWork({roomId,active=false,chat=false}:{roomId:string;active?:boolean;chat?:boolean}) {
  const [selected, select] = useState('');
  const [scene,setScene] = useState<StageState|null>(null);
  const [now,setNow] = useState(Date.now);
  const modal = useRef<HTMLDialogElement>(null);
  const {data,isError,refetch} = useQuery<Snapshot>({
    queryKey:['call-work',roomId],
    queryFn:async ({signal})=>{
      const res = await fetch('/api/v1/voicelog/work/'+encodeURIComponent(roomId),{headers:stageHeaders(),cache:'no-store',signal});
      if (!res.ok) throw new Error(String(res.status));
      return res.json();
    },
    refetchInterval:q=>active ? 1000 : q.state.data?.items?.some(w=>!['完了','止まった'].includes(w.status)) ? 3500 : 15000,
    retry:1,
  });
  useEffect(()=>{const timer=setInterval(()=>setNow(Date.now()),1000);return ()=>clearInterval(timer);},[]);
  useEffect(()=>{setScene(null);select('');void refetch();},[active,roomId,refetch]);
  const items = data?.items || [];
  const picked = items.find(i=>i.id===selected);
  const draft = scene?.card?.proposal_id;
  const showing = draft && items.find(i=>i.cards.some(c=>c.id===draft));
  const latest = items.reduce<Work|undefined>((last,row)=> !last || row.created > last.created ? row : last,undefined);
  const latestId = useRef('');
  useEffect(()=>{
    if(active && latest && latestId.current && latestId.current!==latest.id && !picked?.cards.length && !picked?.approval)select('');
    latestId.current=latest?.id || '';
  },[active,latest?.id,picked?.cards.length,picked?.approval]);
  const newer = latest && scene?.at && Date.parse(latest.created)>Date.parse(scene.at);
  const direct = active && !picked && scene?.direct;
  const useScene = active && scene && !direct && !picked && !showing && !newer;
  const item = picked || (!newer && showing) || (active ? latest : items.find(w=>w.cards.length) || latest);
  const count = items.filter(waiting).length;
  if (chat && !items.length) return null;
  const list = <section aria-label="やること" className={chat ? 'max-h-[28dvh] shrink-0 overflow-y-auto border-b' : 'flex min-h-0 flex-col border-border bg-muted/20 max-md:border-b md:border-r'}>
    <div className="flex items-center justify-between gap-2 px-4 py-3">
      <h2 className="flex items-center gap-2 text-sm font-semibold"><ListChecks className="size-5"/>{chat ? '通話のやること' : 'やること'} <span className="text-muted-foreground">{items.length}</span></h2>
      {count>0 && <span className="text-xs text-amber-700 dark:text-amber-300">要確認 {count}件</span>}
      {active && picked && <button className="text-xs underline" onClick={()=>select('')}>会話に戻る</button>}
    </div>
    {(isError || data?.cards_unavailable) && <button className="mx-3 p-2 text-xs text-amber-600" onClick={()=>void refetch()}>{isError?'一覧':'送信状況'}を更新できませんでした。再読み込み</button>}
    <div className="min-h-0 space-y-2 overflow-y-auto px-3 pb-3">
      {!items.length && <div className="p-2 text-sm text-muted-foreground">{data ? 'まだ頼んだことはありません' : '読み込み中…'}</div>}
      {items.map(w=>{
        const needed=waiting(w);
        const done=w.status==='完了';
        const focus=!chat && !direct && !useScene && item?.id===w.id;
        return <button key={w.id} type="button" aria-pressed={focus} data-work-id={w.id}
          onClick={()=>{select(w.id);if(chat)modal.current?.showModal();}}
          className={`block w-full rounded-xl border p-3 text-left text-sm transition hover:border-primary ${needed?'border-amber-500/50 bg-amber-500/10':'border-border bg-card'} ${focus?'ring-1 ring-inset ring-emerald-500':''}`}>
          <span className="flex items-center justify-between text-xs">
            <span className={`inline-flex items-center gap-1 font-medium ${needed?'text-amber-700 dark:text-amber-300':done?'text-emerald-600 dark:text-emerald-400':w.status==='止まった'?'text-red-500':'text-sky-600 dark:text-sky-300'}`}>
              {done?<Check size={14}/>:needed?<CircleAlert size={14}/>:<Clock3 size={13}/>}{w.status}
            </span>
            <span className="tabular-nums text-muted-foreground">{elapsed(w,now)}</span>
          </span>
          <span className="mt-2 flex items-center gap-3">
            <span className="min-w-0 flex-1">
              <span className="block truncate font-semibold">{w.title}</span>
              <span className="mt-1 line-clamp-2 text-xs leading-5 text-muted-foreground">{w.words.length>85 ? '…'+w.words.replace(/\s+/g,'').slice(-65) : w.words}</span>
            </span>
            {w.media[0] ? <Preview src={w.media[0]} small/> : w.cards.length>0 && <span className="rounded-lg border bg-background p-2"><Mail className="size-4"/><span className="text-xs">{w.cards.length}件</span></span>}
          </span>
          {w.note && <span className="mt-2 line-clamp-2 text-xs leading-5">{w.note}</span>}
          {needed && <span className="mt-2 inline-block rounded-lg bg-amber-300 px-3 py-1.5 text-xs font-semibold text-amber-950">{w.status==='送信待ち'?'文面を確認して送信':'内容を確認して承認'}</span>}
        </button>;
      })}
    </div>
  </section>;
  if(chat) return <>{list}<dialog ref={modal} className="m-auto max-h-[88dvh] w-[min(94vw,1050px)] rounded-xl border bg-background text-foreground backdrop:bg-black/60">
    <button className="sticky top-2 float-right mr-3 rounded-full border bg-background p-2" aria-label="閉じる" onClick={()=>modal.current?.close()}><X size={16}/></button>
    {picked && <Detail item={picked} roomId={roomId} refresh={refetch}/>}
  </dialog></>;
  return <div className="grid min-h-0 flex-1 grid-rows-[minmax(8rem,34%)_minmax(0,1fr)] md:grid-cols-[min(36vw,370px)_minmax(0,1fr)] md:grid-rows-1">
    {list}
    <section aria-label="通話の資料" className="min-w-0 overflow-auto">
      {active && <div className={useScene?'dark min-h-full bg-neutral-950 p-4':'hidden'}>
        <VoiceStage active roomId={roomId} onScene={s=>{
          setScene(s);
          if(s.direct?.rev!==scene?.direct?.rev)select('');
          else if(s.view_id!==scene?.view_id && !picked?.cards.length && !picked?.approval)select('');
        }}/>
      </div>}
      {direct && <CallDirect key={direct.rev} view={direct} room={roomId} session={scene?.session_id||''}/>}
      {!direct && !useScene && (item ? <Detail key={item.id} item={item} roomId={roomId} refresh={refetch}/> : <div className="grid h-full place-content-center justify-items-center gap-3 text-muted-foreground">
        <Headphones className="size-10" strokeWidth={1.4}/><p className="text-sm">{active?'聞いています':'ダンとの通話'}</p>
      </div>)}
    </section>
  </div>;
}
