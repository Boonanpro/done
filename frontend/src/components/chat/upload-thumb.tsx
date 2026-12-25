'use client';

import { useEffect, useState } from 'react';
import { File as FileIcon, Play, RotateCw } from 'lucide-react';
import { percent, type UploadProgress } from '@/lib/resumable-upload';

/** 送った動画の1コマ（受け口が作る絵）。スマホは、再生していない <video> を真っ白のまま出すので、いつもこの絵を重ねる */
export const posterOf = (url: string) => /^\/api\/v1\/files\/[^/?#]+$/.test(url) ? `${url}/poster` : undefined;

// 手元の動画から1コマ取り出す。この端末で開けない形式なら null（送り終わると受け口の絵に替わる）
function firstFrame(file: File, signal: AbortSignal): Promise<string | null> {
  return new Promise(resolve => {
    const url = URL.createObjectURL(file), video = document.createElement('video');
    const end = (value: string | null) => { clearTimeout(timer); video.onseeked = video.onerror = video.onloadeddata = null; video.removeAttribute('src'); video.load(); URL.revokeObjectURL(url); resolve(value); };
    const timer = setTimeout(() => end(null), 15_000);
    signal.addEventListener('abort', () => end(null), { once: true });
    video.muted = true; video.playsInline = true; video.preload = 'auto';
    video.onerror = () => end(null);
    video.onloadeddata = () => { video.currentTime = Math.min(0.5, (video.duration || 0) / 2); };
    video.onseeked = () => {
      const { videoWidth: w, videoHeight: h } = video;
      if (!w || !h) return end(null);
      const scale = Math.min(1, 320 / Math.min(w, h)), canvas = document.createElement('canvas');
      canvas.width = Math.round(w * scale); canvas.height = Math.round(h * scale);
      canvas.getContext('2d')?.drawImage(video, 0, 0, canvas.width, canvas.height);
      try { end(canvas.toDataURL('image/jpeg', 0.8)); } catch { end(null); }
    };
    video.src = url;
  });
}

function VideoStill({ file, url }: { file?: File; url?: string }) {
  const [frame, setFrame] = useState<string | null>(null);
  const [missing, setMissing] = useState(false);
  useEffect(() => {
    if (!file) return;
    const stop = new AbortController();
    void firstFrame(file, stop.signal).then(value => { if (!stop.signal.aborted) setFrame(value); });
    return () => stop.abort();
  }, [file]);
  const src = frame || (url && !missing ? posterOf(url) : undefined);
  return (
    <span style={{ position: 'relative', display: 'block', width: '100%', height: '100%', background: '#3a3f45' }}>
      {/* eslint-disable-next-line @next/next/no-img-element */}
      {src && <img src={src} alt="" onError={() => setMissing(true)} style={{ width: '100%', height: '100%', objectFit: 'cover', display: 'block' }} />}
      <Play aria-hidden fill="#fff" color="#fff" style={{ position: 'absolute', left: 5, bottom: 5, width: 13, height: 13, filter: 'drop-shadow(0 0 2px #000)' }} />
    </span>
  );
}

/**
 * 入力欄の上に並ぶ、付けた物の小さな絵の中身。送っている間は円が満ちていくだけで、数字や秒は出さない
 * （2026-12-25 本人「何秒とか%とかいらん。ただ円が満ちていくアニメーションさえあればいい」）。切れた時は円の所が「続きから送る」の印になる。
 * 置く側は position:relative と大きさを決める。
 */
export function UploadThumb({ kind, name, file, preview, url, progress, failed, onRetry }: {
  kind: 'image' | 'video' | 'file'; name: string; file?: File; preview?: string; url?: string;
  progress?: UploadProgress; failed?: string; onRetry?: () => void;
}) {
  const share = percent(progress), sending = !url && !failed, round = 2 * Math.PI * 14;
  return (
    <>
      {kind === 'image' && (preview || url)
        // eslint-disable-next-line @next/next/no-img-element
        ? <img src={preview || url} alt={name} style={{ width: '100%', height: '100%', objectFit: 'cover', display: 'block' }} />
        : kind === 'video' ? <VideoStill file={file} url={url} />
          : <span style={{ display: 'block', padding: 6, fontSize: 11, lineHeight: 1.3, wordBreak: 'break-all' }}><FileIcon aria-hidden style={{ width: 13, height: 13 }} />{name}</span>}
      {!url && (
        <span style={{ position: 'absolute', inset: 0, display: 'grid', placeItems: 'center', background: '#0000005c' }}>
          {sending ? (
            <svg viewBox="0 0 34 34" width={34} height={34} role="progressbar" aria-label={`${name} を送っています`} aria-valuemin={0} aria-valuemax={100} aria-valuenow={share} style={{ transform: 'rotate(-90deg)' }} data-upload>
              <circle cx={17} cy={17} r={14} fill="none" stroke="#ffffff59" strokeWidth={4} />
              <circle cx={17} cy={17} r={14} fill="none" stroke="#fff" strokeWidth={4} strokeLinecap={share ? 'round' : 'butt'} strokeDasharray={round} strokeDashoffset={round * (1 - share / 100)} style={{ transition: 'stroke-dashoffset .4s linear' }} />
            </svg>
          ) : (
            <button type="button" onClick={onRetry} aria-label="続きから送る" title={failed} data-upload-failed
              style={{ position: 'static', width: 34, height: 34, padding: 0, borderRadius: '50%', display: 'grid', placeItems: 'center', background: '#d64545', color: '#fff', border: 0, cursor: 'pointer' }}>
              <RotateCw aria-hidden style={{ width: 18, height: 18 }} />
            </button>
          )}
        </span>
      )}
    </>
  );
}
