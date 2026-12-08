'use client';

import { AudioLines } from 'lucide-react';

/**
 * 吹き出しの中の音声（[添付ファイル: 名前.m4a (/api/v1/files/…)] など）を、その場で聞ける再生欄にする。
 * 押してもダウンロードにならない（2026-12-08 本人「ダウンロードしなくても普通に聴けるようにしろ」）。
 * 住所はダンのファイルだけ（chat-media.ts playableAudio）。外の音声は今までどおりファイルのリンク。
 */
export function ChatAudio({ name, url, mine = false }: { name: string; url: string; mine?: boolean }) {
  return (
    <div
      className={`flex w-full max-w-[340px] flex-col gap-1 rounded-lg border px-3 py-2 text-sm md:text-[15px] ${mine ? 'border-primary/20 bg-primary/90 text-primary-foreground' : 'border-border bg-card text-foreground shadow-sm'}`}
    >
      <span className="flex min-w-0 items-center gap-2">
        <AudioLines className={`h-4 w-4 shrink-0 ${mine ? '' : 'text-primary'}`} />
        <span className="truncate">{name}</span>
      </span>
      <audio src={url} controls preload="metadata" className="h-9 w-full" />
    </div>
  );
}
