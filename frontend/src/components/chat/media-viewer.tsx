'use client';

import {useEffect,useRef,useState,type MutableRefObject} from 'react';
import * as Dialog from '@radix-ui/react-dialog';
import {ChevronLeft,ChevronRight,RefreshCw,X,ZoomIn,ZoomOut} from 'lucide-react';
import {imageRequest,playableVideo} from '@/lib/chat-media';

export type GalleryItem={url:string;kind:'image'|'video';name?:string};
export function mediaKind(url:string):GalleryItem['kind']|null {
 const path=url.split(/[?#]/)[0];
 if(/\.(mp4|mov|m4v|webm|avi|mkv)$/i.test(path))return 'video';
 if(/\.(png|jpe?g|gif|webp|avif|heic|bmp)$/i.test(path))return 'image';
 return null;
}
export function collectChatMedia(source:Element|null, fallback:GalleryItem[]=[]):GalleryItem[]{
 const scope=source?.closest('[data-media-gallery-scope]');
 const items:GalleryItem[]=[];
 scope?.querySelectorAll('[data-media-items]').forEach(node=>{
  try{const values=JSON.parse(node.getAttribute('data-media-items')||'[]');if(Array.isArray(values))for(const item of values){if(typeof item.url==='string'&&(item.kind==='image'||item.kind==='video'))items.push(item)}}catch{/* Ignore incomplete streamed markup. */}
 });
 // 外の動画は開かない（<video> は Referer を止められない。外の画像は Cookie なし・Referer なしで開く。lib/chat-media.ts）
 return [...items,...fallback].filter((item,i,all)=>all.findIndex(x=>x.url===item.url)===i&&(item.kind!=='video'||playableVideo(item.url)));
}

/* PC のブラウザでも画像を自由に拡大・移動する（2026-12-03 本人「スマホは指でピンチできるがブラウザ版だと細かい部分が見えない」）。
   ホイール・トラックパッドのピンチ＝カーソルの所を中心に拡大縮小、拡大中はドラッグで移動、ダブルクリック＝その所へ寄る／元に戻す、
   キー + − 0、下の帯のボタン。指の操作は今までどおりブラウザのピンチに任せる（touch は触らない）。 */
const MIN_SCALE=1,MAX_SCALE=12;
type Zoom={s:number;x:number;y:number};
export type ZoomHandle={zoomBy:(factor:number)=>void;reset:()=>void};
function ZoomableImage({src,alt,extra,onZoom,handleRef,onError}:{src:string;alt:string;extra:ReturnType<typeof imageRequest>;onZoom:(z:Zoom)=>void;handleRef:MutableRefObject<ZoomHandle|null>;onError:()=>void}){
 const box=useRef<HTMLDivElement|null>(null),img=useRef<HTMLImageElement|null>(null);
 const [z,setZ]=useState<Zoom>({s:1,x:0,y:0});
 const zr=useRef(z);
 const drag=useRef<{id:number;sx:number;sy:number;x:number;y:number}|null>(null);
 const [dragging,setDragging]=useState(false);
 // 画像が画面に収まった時の大きさ（object-contain）。移動はその絵が画面の外へ逃げない範囲に留める。
 const fit=()=>{const b=box.current,i=img.current;if(!b||!i)return {bw:0,bh:0,w:0,h:0};const bw=b.clientWidth,bh=b.clientHeight,nw=i.naturalWidth||bw,nh=i.naturalHeight||bh,k=Math.min(bw/nw,bh/nh);return {bw,bh,w:nw*k,h:nh*k}};
 const clamp=(n:Zoom):Zoom=>{const s=Math.min(MAX_SCALE,Math.max(MIN_SCALE,n.s));if(s<=1.001)return {s:1,x:0,y:0};const f=fit(),mx=Math.max(0,(f.w*s-f.bw)/2),my=Math.max(0,(f.h*s-f.bh)/2);return {s,x:Math.min(mx,Math.max(-mx,n.x)),y:Math.min(my,Math.max(-my,n.y))}};
 const apply=(n:Zoom)=>{const c=clamp(n);zr.current=c;setZ(c);onZoom(c)};
 // (px,py) は画面の真ん中からの位置。そこにある絵の点が動かないように拡大する。
 const zoomAt=(factor:number,px:number,py:number)=>{const o=zr.current,s=Math.min(MAX_SCALE,Math.max(MIN_SCALE,o.s*factor));apply({s,x:px-(px-o.x)*s/o.s,y:py-(py-o.y)*s/o.s})};
 const local=(cx:number,cy:number)=>{const r=box.current!.getBoundingClientRect();return [cx-r.left-r.width/2,cy-r.top-r.height/2] as const};
 useEffect(()=>{handleRef.current={zoomBy:f=>zoomAt(f,0,0),reset:()=>apply({s:1,x:0,y:0})}});
 useEffect(()=>{const b=box.current;if(!b)return;
  const wheel=(e:WheelEvent)=>{e.preventDefault();const unit=e.deltaMode===1?16:e.deltaMode===2?400:1;const d=e.deltaY*unit;const [px,py]=local(e.clientX,e.clientY);zoomAt(Math.exp(-d*(e.ctrlKey?0.01:0.002)),px,py)};
  b.addEventListener('wheel',wheel,{passive:false});
  const resize=()=>apply(zr.current);window.addEventListener('resize',resize);
  return()=>{b.removeEventListener('wheel',wheel);window.removeEventListener('resize',resize)};
 // eslint-disable-next-line react-hooks/exhaustive-deps
 },[]);
 const zoomed=z.s>1;
 return <div ref={box} data-zoom-scale={z.s.toFixed(3)} className="absolute inset-0 overflow-hidden" style={{cursor:zoomed?(dragging?'grabbing':'grab'):'zoom-in'}}
  onPointerDown={e=>{if(e.pointerType==='touch'||e.button!==0||!zoomed)return;e.stopPropagation();e.preventDefault();e.currentTarget.setPointerCapture(e.pointerId);drag.current={id:e.pointerId,sx:e.clientX,sy:e.clientY,x:zr.current.x,y:zr.current.y};setDragging(true)}}
  onPointerMove={e=>{const d=drag.current;if(!d||d.id!==e.pointerId)return;apply({s:zr.current.s,x:d.x+e.clientX-d.sx,y:d.y+e.clientY-d.sy})}}
  onPointerUp={e=>{if(drag.current?.id===e.pointerId){e.stopPropagation();drag.current=null;setDragging(false)}}}
  onPointerCancel={()=>{drag.current=null;setDragging(false)}}
  onDoubleClick={e=>{if(zr.current.s>1){apply({s:1,x:0,y:0});return}const [px,py]=local(e.clientX,e.clientY);zoomAt(3,px,py)}}>
  <img ref={img} src={src} alt={alt} {...extra} draggable={false} className="h-full w-full select-none object-contain" style={{transform:`translate(${z.x}px, ${z.y}px) scale(${z.s})`,transformOrigin:'center center',transition:dragging?'none':'transform 60ms linear',willChange:'transform'}} onLoad={()=>apply(zr.current)} onError={onError}/>
 </div>;
}
export function MediaViewer({items,initialUrl,onClose,returnFocus}:{items:GalleryItem[];initialUrl:string;onClose:()=>void;returnFocus?:HTMLElement|null}){
 useEffect(()=>{const close=(event:MessageEvent)=>{if(event.data?.type==='collab-notification-open')onClose()};navigator.serviceWorker?.addEventListener('message',close);return()=>navigator.serviceWorker?.removeEventListener('message',close)},[onClose]);
 const [index,setIndex]=useState(()=>Math.max(0,items.findIndex(x=>x.url===initialUrl)));
 const [retry,setRetry]=useState(0),[failed,setFailed]=useState(false);
 const gesture=useRef<{x:number;y:number}|null>(null);
 const videoRef=useRef<HTMLVideoElement|null>(null);
 const zoomHandle=useRef<ZoomHandle|null>(null);
 const [zoom,setZoom]=useState(1);
 const en=typeof document!=='undefined'&&document.documentElement.lang.startsWith('en');
 const label=(english:string,japanese:string)=>en?english:japanese;
 const item=items[index];
 const go=(next:number)=>{if(next<0||next>=items.length)return;setFailed(false);setRetry(0);setZoom(1);setIndex(next)};
 if(!item)return null;
 const control='flex h-12 w-12 shrink-0 items-center justify-center rounded-full bg-white/10 text-white hover:bg-white/20 focus-visible:outline-2 focus-visible:outline-white disabled:opacity-25';
 return <Dialog.Root open onOpenChange={open=>{if(!open)onClose()}}><Dialog.Portal>
  <Dialog.Overlay className="fixed inset-0 z-[200] bg-black/95"/>
  <Dialog.Content aria-describedby={undefined} onCloseAutoFocus={e=>{if(returnFocus){e.preventDefault();returnFocus.focus()}}} data-media-viewer="" onKeyDown={e=>{if(e.target instanceof HTMLVideoElement)return;if(e.code==='Space'){/* スペースは開いている動画だけを再生・停止する（裏のエディターのタイムラインに渡さない。2026-11-27 本人） */e.preventDefault();e.stopPropagation();const v=videoRef.current;if(v){if(v.paused)void v.play().catch(()=>{});else v.pause()}return}if(item.kind==='image'&&(e.key==='+'||e.key==='='||e.key==='-'||e.key==='0')&&!e.metaKey&&!e.ctrlKey){e.preventDefault();const h=zoomHandle.current;if(h){if(e.key==='0')h.reset();else h.zoomBy(e.key==='-'?1/1.5:1.5)}return}if(e.key==='ArrowLeft'){e.preventDefault();go(index-1)}if(e.key==='ArrowRight'){e.preventDefault();go(index+1)}}} onKeyUp={e=>{if(e.code==='Space'&&!(e.target instanceof HTMLVideoElement)){e.preventDefault();e.stopPropagation()}}} className="fixed inset-0 z-[201] flex flex-col bg-black text-white outline-none" style={{paddingTop:'max(8px, env(safe-area-inset-top))',paddingBottom:'max(8px, env(safe-area-inset-bottom))'}}>
   <Dialog.Title className="sr-only">{label('Chat media','チャットのメディア')}</Dialog.Title>
   <header className="flex shrink-0 items-center justify-between px-4 py-1"><span aria-live="polite" className="text-sm tabular-nums">{index+1} / {items.length}</span><Dialog.Close className={control} aria-label={label('Close media','メディアを閉じる')}><X/></Dialog.Close></header>
   <div className="relative flex min-h-0 flex-1 items-center justify-center overflow-hidden" style={{touchAction:'pan-y pinch-zoom'}} onPointerDown={e=>{if(!e.isPrimary)return;const rect=e.currentTarget.getBoundingClientRect();if(item.kind==='video'&&e.clientY>rect.bottom-80)return;if(zoom>1)return;gesture.current={x:e.clientX,y:e.clientY}}} onPointerCancel={()=>{gesture.current=null}} onPointerUp={e=>{const start=gesture.current;gesture.current=null;if(!start)return;const dx=e.clientX-start.x,dy=e.clientY-start.y;if(Math.abs(dx)>55&&Math.abs(dx)>Math.abs(dy)*1.4)go(index+(dx<0?1:-1))}}>
    {item.kind==='video'?(playableVideo(item.url)&&<video ref={videoRef} key={`${item.url}-${retry}`} src={item.url} controls autoPlay playsInline preload="metadata" className="h-full w-full object-contain" onError={()=>setFailed(true)}/>):<ZoomableImage key={`${item.url}-${retry}`} src={item.url} alt={item.name||label('Photo','画像')} extra={imageRequest(item.url)} handleRef={zoomHandle} onZoom={z=>setZoom(z.s)} onError={()=>setFailed(true)}/>}
    {(failed||(item.kind==='video'&&!playableVideo(item.url)))&&<div role="alert" className="absolute inset-0 flex flex-col items-center justify-center gap-4 bg-black"><p>{label('Could not load this media','メディアを読み込めませんでした')}</p><button type="button" className={control} aria-label={label('Retry','再試行')} onClick={()=>{setFailed(false);setRetry(x=>x+1)}}><RefreshCw/></button></div>}
   </div>
   <footer className="flex shrink-0 items-center justify-between gap-4 px-4 py-2"><button type="button" className={control} disabled={index===0} onClick={()=>go(index-1)} aria-label={label('Previous media','前のメディア')}><ChevronLeft/></button><div className="flex min-w-0 flex-1 items-center justify-center gap-2">{item.kind==='image'&&!failed&&<div className="flex shrink-0 items-center gap-1"><button type="button" className={control} disabled={zoom<=1} onClick={()=>zoomHandle.current?.zoomBy(1/1.5)} aria-label={label('Zoom out','縮小')}><ZoomOut/></button><button type="button" data-zoom-reset="" className="h-12 min-w-16 rounded-full px-3 text-sm tabular-nums text-white hover:bg-white/20" onClick={()=>zoomHandle.current?.reset()} aria-label={label('Reset zoom','元の大きさに戻す')}>{Math.round(zoom*100)}%</button><button type="button" className={control} disabled={zoom>=MAX_SCALE} onClick={()=>zoomHandle.current?.zoomBy(1.5)} aria-label={label('Zoom in','拡大')}><ZoomIn/></button></div>}<span className="hidden truncate text-sm sm:inline">{item.name||''}</span></div><button type="button" className={control} disabled={index===items.length-1} onClick={()=>go(index+1)} aria-label={label('Next media','次のメディア')}><ChevronRight/></button></footer>
  </Dialog.Content>
 </Dialog.Portal></Dialog.Root>;
}
