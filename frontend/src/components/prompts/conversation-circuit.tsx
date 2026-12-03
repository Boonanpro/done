'use client';

import { useEffect, useImperativeHandle, useRef, useState, type Ref } from 'react';
import { Activity, AudioLines, CircleStop, Play, History as HistoryIcon, Radio, X } from 'lucide-react';
import { ApiError } from '@/lib/api-client';
import { promptRequest, promptsChat } from '@/lib/prompts-api';
import { RequestPlayback, type MapActions } from './request-playback';
import { NODES } from './architecture';
import { silentTrial, localStep, type CircuitStep } from '@/components/prompts/circuit-audio';

type Room = {id:string; title:string; editor:boolean};
type Item = {origin?:string; id:string; title:string; at:string; state:string; kind:string};
type History = {items:Item[]; selected:string; steps:CircuitStep[]};
const empty: History = {items:[], selected:'', steps:[]};
const nodes: Record<string, string> = Object.fromEntries(NODES.map(n => [n.id, n.name]));
nodes.tool = '道具';
nodes.error = 'エラー';
const field = 'w-full rounded-lg border border-stone-300 bg-white px-3 py-2 text-sm text-stone-900';
const button = 'rounded-lg border border-stone-300 bg-white px-3 py-2 text-sm font-semibold hover:bg-stone-100 disabled:opacity-40';
const chip = 'max-w-72 shrink-0 truncate rounded-md border border-stone-300 bg-white px-2 py-1 text-xs font-semibold hover:bg-stone-100 disabled:opacity-40';
const format = (date: string) => new Date(date).toLocaleString('ja-JP', {month:'numeric', day:'numeric', hour:'2-digit', minute:'2-digit'});
const reason = (error: unknown) => error instanceof ApiError ? String((error.data as {detail?:string})?.detail || '記録を取得できませんでした。')
  : error instanceof Error ? error.message : '記録を取得できませんでした。';
const templates = ['この字幕をもう少し大きくして', '明日の予定を教えて', '今どこまで進んでる？'];
export type TrialChannel = 'voice' | 'editor' | 'chat';
export type TrialControls = { open: (channel: TrialChannel) => void };
export function ConversationCircuit({visible, controls, ...props}: MapActions & {visible:boolean; controls?: Ref<TrialControls>}) {
  const [trialView, setTrialView] = useState<'current' | 'previous' | 'actual'>('current');
  const [rooms,setRooms]=useState<Room[]>([]), [room,setRoom]=useState('');
  const [section,setSection]=useState<'idle'|'live'|'history'|'trial'>('idle'), [kind,setKind]=useState('');
  const [selected,select]=useState(''), [history,saveHistory]=useState<History>(empty);
  const [channel,setChannel]=useState<'chat'|'editor'|'voice'>('chat'), [execute,setExecute]=useState(false);
  const [input,setInput]=useState(''), [file,setFile]=useState<File|null>(null);
  const [steps,setSteps]=useState<CircuitStep[]>([]), [baseline,setBaseline]=useState<CircuitStep[]>([]);
  const [busy,setBusy]=useState(false), [error,setError]=useState(''), [historyError,setHistoryError]=useState('');
  const [origin,setOrigin]=useState('');
  const [liveItems,setLiveItems]=useState<Array<Item & {room:string}>>([]);
  const [liveError,setLiveError]=useState('');
  const [loadedLive,setLoadedLive]=useState(false);
  useEffect(()=>{
    if (!visible) return;
    let active=true, timer: ReturnType<typeof setTimeout>;
    async function refresh(){
      try {
        if (document.visibilityState !== 'hidden'){
          const rows = await promptRequest<Array<Item & {room:string}>>('/circuit/active');
          if (active){setLiveItems(rows);setLiveError('');setLoadedLive(true);}
        }
      } catch(e){if(active)setLiveError(reason(e));}
      finally {if(active)timer=setTimeout(refresh,5000);}
    }
    void refresh();
    return ()=>{active=false;clearTimeout(timer);};
  },[visible]);
  const controller=useRef<AbortController|null>(null);
  const actionLock=useRef(false);
  const available=rooms.filter(r=>section!=='trial' || channel==='voice' || r.editor===(channel==='editor'));
  const roomTitle=rooms.find(r=>r.id===room)?.title || '';
  useEffect(()=>{
    let active=true;
    promptRequest<Room[]>('/circuit/rooms').then(rows=>{if(active){
      const q=new URLSearchParams(window.location.search);
      const requested=rows.find(r=>r.id===q.get('room'));
      setRooms(rows);setRoom(requested?.id || rows[0]?.id || '');
      if(requested)select(q.get('selected') || '');
      if(requested || q.get('circuit')==='1')setSection('history');
    }}).catch(e=>{if(active)setError(reason(e));});
    return ()=>{active=false;controller.current?.abort();};
  },[]);
  useEffect(()=>{
    if(!visible || !room || (section!=='history' && section!=='live' && !(execute && channel==='voice' && selected.startsWith('voice/'))))return;
    let active=true, timer:ReturnType<typeof setTimeout>;
    const refresh=async()=>{
      try{
        if(document.visibilityState!=='hidden'){
          const q=new URLSearchParams({room,selected});
          const got=await promptRequest<History>('/circuit/history?'+q);
          if(active){
            const accepted=origin && got.items.find(i=>i.origin===origin);
            if(accepted){select(accepted.id);setOrigin('');setSection('live');}
            else if(!selected && !origin && got.selected)select(got.selected);
            saveHistory(got);setHistoryError('');
          }
        }
      }catch(e){if(active)setHistoryError(reason(e));}
      finally{if(active)timer=setTimeout(refresh,3000);}
    };
    void refresh();
    return ()=>{active=false;clearTimeout(timer);};
  },[room,selected,section,origin,execute,channel,visible]);
  function changeRoom(id:string){
    setTrialView('current');setRoom(id);setKind('');setOrigin('');select('');saveHistory(empty);setSteps([]);setBaseline([]);setExecute(false);setError('');setHistoryError('');
  }
  function chooseChannel(next:typeof channel){
    setTrialView('current');setChannel(next);setExecute(false);setFile(null);setSteps([]);setBaseline([]);setError('');
    const nextRooms=rooms.filter(r=>next==='voice'||r.editor===(next==='editor'));
    if(!nextRooms.some(r=>r.id===room))changeRoom(nextRooms[0]?.id || '');
  }
  function mode(next:typeof section){
    setSection(next);setError('');setExecute(false);
    if(next==='trial' && channel!=='voice' && !rooms.some(r=>r.id===room && r.editor===(channel==='editor'))) {
      changeRoom(rooms.find(r=>r.editor===(channel==='editor'))?.id || '');
    }
  }
  async function run(){
    if(actionLock.current || !room || (!input.trim()&&!file))return;
    if(execute&&!window.confirm('「'+roomTitle+'」で次の依頼を実行しますか？\n\n'+(file?.name||input)))return;
    actionLock.current=true;setBusy(true);setError('');
    const ac=new AbortController();controller.current=ac;
    setTrialView('current');
    if(steps.length)setBaseline(steps);
    setSteps([]);select('');saveHistory(empty);
    const append=(...rows:CircuitStep[])=>{if(!ac.signal.aborted)setSteps(prev=>[...prev,...rows]);};
    try{
      if(channel==='voice'){
        await silentTrial({room,preview:!execute,words:input,file,signal:ac.signal,append,
          session:id=>{select('voice/'+id);}});
      }else if(execute){
        const messageId=crypto.randomUUID();
        await promptsChat.send(input,room,messageId);
        setOrigin(messageId);
        append(localStep('chat','部屋に届いた依頼',input));
        select('');setKind('チャット');setSection('history');
      }else{
        append(...await promptRequest<CircuitStep[]>('/circuit/preview',{room,channel:'chat',words:input}));
      }
    }catch(e){setError(reason(e));}
    finally{actionLock.current=false;setBusy(false);controller.current=null;}
  }
  useImperativeHandle(controls, () => ({open(next) {
    if (busy) return;
    if (next !== channel) chooseChannel(next);
    setSection('trial'); setExecute(false); setError('');
  }}));
  const items=history.items.filter(i=>!kind||i.kind===kind);
  const shown=selected||history.selected;
  function watchRequest(item:Item & {room:string}){
    changeRoom(item.room);select(item.id);setSection('live');
  }
  const selectedSteps=!origin && shown===history.selected && items.some(i=>i.id===shown) ? history.steps : [];
  const selectedItem=items.find(i=>i.id===shown);
  // ボードの時は上の帯だけ細く出し、残りを全部ボードに使う（2026-11-24 本人「表示領域を最大限でかく」）
  return <div className="flex min-h-0 min-w-0 flex-1 flex-col gap-1.5">
      <div className="flex shrink-0 items-center gap-1.5 rounded-xl border border-stone-200 bg-white px-2 py-1">
        <h2 className="flex shrink-0 items-center gap-1 text-xs font-bold"><Radio size={14} className="text-emerald-700"/>今動いている依頼</h2>
        <div className="flex min-w-0 flex-1 items-center gap-1.5 overflow-x-auto">
        {liveError ? <span role="alert" className="text-xs text-rose-800">{liveError}</span> : !liveItems.length && <span className="text-xs text-stone-500">{loadedLive?'現在はありません':'確認中…'}</span>}
        {liveItems.map(item=><button key={item.room+item.id} disabled={busy} title={[(rooms.find(r=>r.id===item.room)?.title), item.state, item.title].filter(Boolean).join(' · ')}
          aria-pressed={section==='live' && item.id===selected && item.room===room} onClick={()=>watchRequest(item)}
          className={chip+' aria-pressed:border-emerald-700 aria-pressed:bg-emerald-50'}>{item.kind} · {item.title}{item.state==='受付' || item.state.includes('待ち') ? '（'+item.state+'）' : ''}</button>)}
        </div>
        <div className="flex shrink-0 gap-1">
          {([['trial','依頼を試す',Activity],['history','前の会話を流し直す',HistoryIcon]] as const).map(([id,title,Icon])=>
            <button key={id} disabled={busy} onClick={()=>{mode(section===id?'idle':id);}} aria-pressed={section===id}
              className={chip+' inline-flex items-center gap-1 aria-pressed:border-emerald-700'}><Icon size={13}/>{title}</button>)}
          {section!=='idle' && <button type="button" aria-label="閉じる" title="閉じる" className="rounded-full p-1 text-stone-500 hover:bg-stone-100 hover:text-stone-900 disabled:opacity-40" disabled={busy} onClick={()=>mode('idle')}><X size={16}/></button>}
        </div>
      </div>
      {section==='trial' && <div className="flex flex-wrap gap-2">{([['chat','チャット'],['editor','エディターの会話'],['voice','音声（無音）']] as const).map(([id,title])=><button key={id} aria-pressed={channel===id} disabled={busy} onClick={()=>chooseChannel(id)} className={button+' '+(channel===id?'ring-2 ring-emerald-700':'')}>{title}</button>)}</div>}
      {(section==='history' || section==='trial') && <label className="block space-y-1 text-sm font-semibold">会話の部屋<select disabled={busy} className={field} value={room} onChange={e=>changeRoom(e.target.value)}>
        {!available.length&&<option value="">部屋がありません</option>}{available.map(r=><option key={r.id} value={r.id}>{r.title}</option>)}</select></label>}
      {error && <p role="alert" className="rounded-lg bg-rose-50 p-3 text-sm text-rose-900">{error}</p>}
      {section==='idle'?<div className="relative min-h-0 flex-1 overflow-hidden rounded-xl border border-stone-200">{props.renderDiagram()}</div>:<div className="min-h-0 flex-1 space-y-3 overflow-y-auto overscroll-contain">{section==='history' || section==='live'?<>
        {origin && <p className="text-sm">依頼が届きました。受付の記録を待っています。</p>}
        {historyError && <p role="alert" className="text-sm text-rose-800">{historyError}</p>}
        {section==='history' && <div className="flex flex-wrap items-end gap-3">
          <label className="space-y-1 text-sm">種類<select className={field} value={kind} onChange={e=>{const k=e.target.value;setKind(k);select(history.items.find(i=>!k||k===i.kind)?.id||'');}}>
            {['','チャット','音声','並行作業'].map(k=><option key={k} value={k}>{k||'すべて'}</option>)}</select></label>
          <label className="min-w-0 flex-1 space-y-1 text-sm">会話・作業<select className={field} value={shown} onChange={e=>{select(e.target.value);}}>
            {items.map(i=><option key={i.id} value={i.id}>{format(i.at)} · {i.kind} · {i.title}（{i.state}）</option>)}</select></label>
        </div>}
        {section==='live' && <h3 className="text-sm font-semibold">{selectedItem?.title || liveItems.find(i=>i.id===selected)?.title || roomTitle}</h3>}
        {shown && history.selected===shown && !selectedSteps.length && <p className="text-xs text-stone-600">この依頼の作業記録はまだありません。</p>}
        <RequestPlayback {...props} key={room+shown} live={section==='live'} steps={selectedSteps}/>
      </>:<>
        <div className="space-y-3 rounded-xl border border-stone-200 bg-white p-4">
          <label className="block space-y-1 text-sm font-semibold">依頼の内容<textarea className={field} rows={3} value={input} maxLength={channel==='voice'?800:8000} disabled={busy||!!file} onChange={e=>setInput(e.target.value)}/></label>
          <div className="flex flex-wrap gap-2">{templates.map(t=><button disabled={busy||!!file} key={t} className="rounded-full border px-3 py-1 text-xs hover:bg-stone-100" onClick={()=>setInput(t)}>{t}</button>)}</div>
          {channel==='voice'&&<label className="block space-y-1 text-sm"><span className="flex items-center gap-1"><AudioLines size={15}/>入力文の読み上げ、または音声ファイル（90秒まで）</span><input type="file" accept="audio/*" disabled={busy} onChange={e=>setFile(e.target.files?.[0]||null)}/></label>}
          <label className="flex items-center gap-2 text-sm"><input type="checkbox" checked={execute} disabled={busy} onChange={e=>setExecute(e.target.checked)}/>この部屋で実際の作業まで進める</label>
          <div className="flex flex-wrap items-center gap-3"><button className="inline-flex items-center gap-2 rounded-lg bg-emerald-900 px-4 py-2 text-sm font-semibold text-white disabled:opacity-40" disabled={busy||!room||(!file&&!input.trim())} onClick={()=>void run()}><Play size={15}/>{execute?'実際に依頼する':'渡す直前まで試す'}</button>
          {busy&&<span className="text-sm">実行中…</span>}{busy&&channel==='voice'&&<button className={button} onClick={()=>controller.current?.abort()}><CircleStop size={16}/>音声テストを終了</button>}</div>
        </div>
        {(baseline.length > 0 || (execute && history.steps.length > 0)) && <div className="flex gap-2">
          {(['current','previous','actual'] as const).filter(v => v === 'current' || (v === 'previous' ? baseline.length > 0 : execute && history.steps.length > 0)).map(v =>
            <button key={v} aria-pressed={trialView === v} className={button + (trialView === v ? ' ring-2 ring-emerald-700' : '')} onClick={() => setTrialView(v)}>{{current:'今回',previous:'前回',actual:'実際の作業'}[v]}</button>)}
        </div>}
        {baseline.length > 0 && steps.length > 0 && <details>
          <summary className="cursor-pointer text-sm">前回と今回の記録を比べる</summary>
          <div className="grid gap-3 py-2 sm:grid-cols-2">
            {[baseline, steps].map((rows, i) => <div key={i} className="min-w-0 rounded-lg border bg-white p-3 text-sm">
              <h3 className="font-semibold">{i === 0 ? '前回' : '今回'}</h3>
              <ol className="mt-2 max-h-80 space-y-2 overflow-auto">{rows.map((s, n) => <li key={n}>
                <strong>{n+1}. {nodes[s.node] || s.node} · {s.label}</strong>
                {s.detail && <p className="whitespace-pre-wrap break-words">{s.detail}</p>}
              </li>)}</ol>
            </div>)}
          </div>
        </details>}
        <RequestPlayback {...props} key={room+trialView} live={busy || trialView==='actual'} steps={trialView === 'previous' ? baseline : trialView === 'actual' ? history.steps : steps}/>
        {selected.startsWith('voice/')&&!busy&&<button className={button} onClick={()=>{setKind('音声');setSection('history');}}>この音声から始まった作業を見る</button>}
      </>}</div>}
  </div>;
}
