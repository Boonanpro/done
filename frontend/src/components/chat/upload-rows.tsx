'use client';

import { RotateCw, X } from 'lucide-react';
import { percent, uploadLine, type UploadProgress } from '@/lib/resumable-upload';

export type PendingUpload = { id: string; file: File; abort: AbortController; startedAt: number; progress?: UploadProgress; failed?: string };

/** 送っている途中の添付。名前・何%・残り時間と、進む棒。切れた物は「続きから送る」。 */
export function UploadRows({ items, onRetry, onRemove }: { items: PendingUpload[]; onRetry: (item: PendingUpload) => void; onRemove: (item: PendingUpload) => void }) {
  if (!items.length) return null;
  return (
    <div className="mb-2 flex flex-col gap-1.5" data-chat-uploads>
      {items.map(item => (
        <div key={item.id} className={`rounded-lg border px-2.5 py-2 text-xs ${item.failed ? 'border-destructive/60' : 'border-border'} bg-muted/50`}>
          <div className="flex items-center gap-2">
            <span className="min-w-0 flex-1 truncate font-medium">{item.file.name}</span>
            {item.failed && (
              <button type="button" onClick={() => onRetry(item)} className="inline-flex shrink-0 items-center gap-1 rounded-md border px-2 py-1 font-medium hover:bg-muted">
                <RotateCw className="h-3 w-3" />続きから送る
              </button>
            )}
            <button type="button" onClick={() => onRemove(item)} className="shrink-0 p-1 text-muted-foreground hover:text-foreground" aria-label="送るのをやめる"><X className="h-3.5 w-3.5" /></button>
          </div>
          <div className="mt-1.5 h-1.5 overflow-hidden rounded-full bg-border" role="progressbar" aria-valuemin={0} aria-valuemax={100} aria-valuenow={percent(item.progress)}>
            <div className={`h-full rounded-full transition-[width] duration-300 ${item.failed ? 'bg-destructive' : 'bg-primary'}`} style={{ width: `${percent(item.progress)}%` }} />
          </div>
          {/* eslint-disable-next-line react-hooks/purity -- 進むたびに描き直すので、その時の時刻で残りを出す */}
          <p className={`mt-1 tabular-nums ${item.failed ? 'text-destructive' : 'text-muted-foreground'}`}>{item.failed || uploadLine(item.progress, item.startedAt, Date.now())}</p>
        </div>
      ))}
    </div>
  );
}
