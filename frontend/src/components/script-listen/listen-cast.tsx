'use client';

// 台本室の「登場人物」と「声」（2026-12-02 本人「複数の声の種類を切り替えて…男女2種類ずつ」「#ヨダ #スヤ…読み上げちゃう。
// 読み上げない登場人物の札を入れるパーツ」「機能として追加して終わりではなく…ちゃんと使いやすいエディターに」）。
// - 札はドキュメントでは「＃名前」だけの段落。画面では色の付いた札になり、読み上げない。その下の文はその人物の声で読む。
// - 「＋ 入れる」: 今いる段落の上に札（今までの人物か新しい人物）を入れる。画像もここから。
// - 「声」: 人物ごとの声と、札の無い文の声。▶ で試しの一言を聞ける。札を押しても、その人物の声をその場で変えられる。
import { useEffect, useRef, useState } from 'react';
import { ChevronDown, ImagePlus, Loader2, Play, Plus, UserRound, Volume2 } from 'lucide-react';
import { toast } from 'sonner';

import { cn } from '@/lib/utils';
import { listenApi, type CastMember, type Voice } from '@/lib/script-listen-api';
import { castColor } from './editor-dom';

/** Closes a menu when the owner presses anywhere outside it. */
function useOutside(ref: React.RefObject<HTMLElement | null>, open: boolean, close: () => void) {
  useEffect(() => {
    if (!open) return;
    const on = (e: PointerEvent) => { if (ref.current && !ref.current.contains(e.target as Node)) close(); };
    const key = (e: KeyboardEvent) => { if (e.key === 'Escape') close(); };
    document.addEventListener('pointerdown', on, true);
    document.addEventListener('keydown', key);
    return () => { document.removeEventListener('pointerdown', on, true); document.removeEventListener('keydown', key); };
  }, [ref, open, close]);
}

// Keeps the caret in the script while a menu is used: the inserted tag goes where the owner was writing.
const keepCaret = (e: React.MouseEvent) => e.preventDefault();

let sampleEl: HTMLAudioElement | null = null;
/** Plays a short line in that voice. */
export function useSample() {
  const [busy, setBusy] = useState<string | null>(null);
  const play = async (voice: string) => {
    setBusy(voice);
    try {
      const blob = await listenApi.voiceSample(voice);
      sampleEl?.pause();
      sampleEl = new Audio(URL.createObjectURL(blob));
      await sampleEl.play();
    } catch {
      toast.error('試しの声を作れませんでした。少し待ってからもう一度押してください。');
    } finally {
      setBusy(null);
    }
  };
  return { busy, play };
}

function VoicePick({ voices, value, onChange, sample, label }: {
  voices: Voice[]; value: string; onChange: (v: string) => void; sample: ReturnType<typeof useSample>; label: string;
}) {
  return (
    <div className="flex items-center gap-1">
      <select
        aria-label={label}
        value={value}
        onChange={e => onChange(e.target.value)}
        className="min-w-0 flex-1 rounded-md border border-stone-300 bg-white px-1.5 py-1 text-[12.5px]"
      >
        <optgroup label="男性">{voices.filter(v => v.gender !== 'f').map(v => <option key={v.id} value={v.id}>{v.name}</option>)}</optgroup>
        <optgroup label="女性">{voices.filter(v => v.gender === 'f').map(v => <option key={v.id} value={v.id}>{v.name}</option>)}</optgroup>
      </select>
      <button
        type="button"
        aria-label={`${label}を試しに聞く`}
        title="試しに聞く"
        onMouseDown={keepCaret}
        onClick={() => void sample.play(value)}
        className="flex h-7 w-7 shrink-0 items-center justify-center rounded-full border border-stone-300 bg-white text-stone-700 active:bg-stone-100"
      >
        {sample.busy === value ? <Loader2 className="h-3.5 w-3.5 animate-spin" /> : <Play className="ml-px h-3.5 w-3.5 fill-current" />}
      </button>
    </div>
  );
}

const shortOf = (voices: Voice[], id: string) => voices.find(v => v.id === id)?.short || voices.find(v => v.id === id)?.name || id;

/** The header's 「声」: each character's voice and the voice of lines without a character. */
export function VoiceButton({ voices, cast, voice, onNarration, onCast }: {
  voices: Voice[]; cast: CastMember[]; voice: string;
  onNarration: (v: string) => void; onCast: (name: string, v: string) => void;
}) {
  const [open, setOpen] = useState(false);
  const ref = useRef<HTMLDivElement>(null);
  useOutside(ref, open, () => setOpen(false));
  const sample = useSample();
  const names = cast.map(c => c.name);
  return (
    <div ref={ref} className="relative shrink-0">
      <button
        type="button"
        data-testid="voice-toggle"
        aria-expanded={open}
        title="声を選ぶ（登場人物ごと）"
        onMouseDown={keepCaret}
        onClick={() => setOpen(v => !v)}
        className={cn('flex items-center gap-1 rounded-md border px-2 py-1 text-[12px]', open ? 'border-stone-800 bg-stone-800 text-white' : 'border-stone-300 bg-white text-stone-700')}
      >
        <Volume2 className="h-3.5 w-3.5" />
        <span className="hidden sm:inline">声</span>
        {cast.length > 0 && (
          <span className="flex -space-x-0.5">{cast.slice(0, 4).map(c => <span key={c.name} className={cn('h-2 w-2 rounded-full ring-1 ring-white', castColor(names, c.name).dot)} />)}</span>
        )}
        <ChevronDown className="h-3 w-3 opacity-60" />
      </button>
      {open && (
        <div data-testid="voice-panel" className="fixed inset-x-3 top-12 z-50 rounded-lg border border-stone-200 bg-white p-3 text-stone-800 shadow-lg sm:absolute sm:inset-x-auto sm:right-0 sm:top-full sm:mt-1 sm:w-[19rem]">
          {cast.length > 0 && (
            <>
              <div className="mb-1.5 text-[12px] font-semibold text-stone-500">登場人物の声</div>
              <div className="space-y-2">
                {cast.map(c => (
                  <div key={c.name} className="flex items-center gap-2">
                    <span className={cn('w-16 shrink-0 truncate rounded-md px-1.5 py-0.5 text-center text-[12.5px] font-bold', castColor(names, c.name).chip)}>{c.name}</span>
                    <div className="min-w-0 flex-1"><VoicePick voices={voices} value={c.voice} onChange={v => onCast(c.name, v)} sample={sample} label={`${c.name}の声`} /></div>
                  </div>
                ))}
              </div>
              <div className="my-3 border-t border-stone-100" />
            </>
          )}
          <div className="mb-1.5 text-[12px] font-semibold text-stone-500">{cast.length ? '札の無い文の声' : '読み上げる声'}</div>
          <VoicePick voices={voices} value={voice} onChange={onNarration} sample={sample} label="札の無い文の声" />
          <p className="mt-3 text-[11.5px] leading-relaxed text-stone-500">
            {cast.length
              ? '札の下の文は、次の札までその人物の声で読みます。札は読み上げません。'
              : '「＋ 入れる」から登場人物の札を入れると、人物ごとに声を分けられます。'}
          </p>
        </div>
      )}
    </div>
  );
}

/** The header's 「＋ 入れる」: a character's tag above the paragraph the caret is in, or a picture. */
export function InsertButton({ names, disabled, imageBusy, onSpeaker, onImage }: {
  names: string[]; disabled: boolean; imageBusy: boolean; onSpeaker: (name: string) => void; onImage: () => void;
}) {
  const [open, setOpen] = useState(false);
  const [typing, setTyping] = useState(false);
  const [name, setName] = useState('');
  const ref = useRef<HTMLDivElement>(null);
  const close = () => { setOpen(false); setTyping(false); setName(''); };
  useOutside(ref, open, close);
  const add = () => {
    const n = name.replace(/[#＃\s]/g, '').slice(0, 16);
    if (!n) return;
    close();
    onSpeaker(n);
  };
  return (
    <div ref={ref} className="relative shrink-0">
      <button
        type="button"
        data-testid="insert-toggle"
        aria-expanded={open}
        title="登場人物の札・画像を入れる"
        disabled={disabled}
        onMouseDown={keepCaret}
        onClick={() => setOpen(v => !v)}
        className={cn('flex items-center gap-1 rounded-md border px-2 py-1 text-[12px] disabled:opacity-40', open ? 'border-stone-800 bg-stone-800 text-white' : 'border-stone-300 bg-white text-stone-700')}
      >
        {imageBusy ? <Loader2 className="h-3.5 w-3.5 animate-spin" /> : <Plus className="h-3.5 w-3.5" />}
        <span className="hidden sm:inline">入れる</span>
      </button>
      {open && (
        <div data-testid="insert-menu" className="fixed inset-x-3 top-12 z-50 rounded-lg border border-stone-200 bg-white p-1.5 text-[13px] text-stone-800 shadow-lg sm:absolute sm:inset-x-auto sm:right-0 sm:top-full sm:mt-1 sm:w-60">
          <div className="px-2 pb-1 pt-1 text-[11.5px] font-semibold text-stone-500">登場人物の札（読み上げない）</div>
          {names.map(n => (
            <button
              key={n}
              type="button"
              onMouseDown={keepCaret}
              onClick={() => { close(); onSpeaker(n); }}
              className="flex w-full items-center gap-2 rounded-md px-2 py-1.5 text-left hover:bg-stone-100"
            >
              <span className={cn('rounded-md px-1.5 py-0.5 text-[12.5px] font-bold', castColor(names, n).chip)}>＃{n}</span>
              <span className="text-[11.5px] text-stone-400">を今の段落の上に</span>
            </button>
          ))}
          {typing ? (
            <form className="flex items-center gap-1 px-1 py-1" onSubmit={e => { e.preventDefault(); add(); }}>
              <input
                autoFocus
                value={name}
                onChange={e => setName(e.target.value)}
                placeholder="人物の名前"
                className="min-w-0 flex-1 rounded-md border border-stone-300 px-2 py-1 text-[13px]"
              />
              <button type="submit" className="rounded-md bg-stone-800 px-2 py-1 text-[12px] text-white">入れる</button>
            </form>
          ) : (
            <button
              type="button"
              onMouseDown={keepCaret}
              onClick={() => setTyping(true)}
              className="flex w-full items-center gap-2 rounded-md px-2 py-1.5 text-left hover:bg-stone-100"
            >
              <UserRound className="h-4 w-4 text-stone-500" />新しい登場人物
            </button>
          )}
          <div className="my-1 border-t border-stone-100" />
          <button
            type="button"
            data-testid="image-add"
            onMouseDown={keepCaret}
            onClick={() => { close(); onImage(); }}
            className="flex w-full items-center gap-2 rounded-md px-2 py-1.5 text-left hover:bg-stone-100"
          >
            <ImagePlus className="h-4 w-4 text-stone-500" />画像<span className="text-[11.5px] text-stone-400">（今の段落の下に）</span>
          </button>
        </div>
      )}
    </div>
  );
}

/** The small menu under a character's tag when it is pressed: that character's voice, or make the tag someone else's. */
export function SpeakerMenu({ at, voices, cast, onVoice, onSwitch, onClose }: {
  at: { name: string; top: number; left: number };
  voices: Voice[]; cast: CastMember[];
  onVoice: (name: string, v: string) => void; onSwitch: (to: string) => void; onClose: () => void;
}) {
  const ref = useRef<HTMLDivElement>(null);
  useOutside(ref, true, onClose);
  const sample = useSample();
  const names = cast.map(c => c.name);
  const me = cast.find(c => c.name === at.name);
  return (
    <div
      ref={ref}
      data-testid="speaker-menu"
      data-sheet
      style={{ top: at.top, left: Math.max(0, at.left) }}
      className="absolute z-40 w-64 rounded-lg border border-stone-200 bg-white p-2.5 text-stone-800 shadow-lg"
      onMouseDown={keepCaret}
    >
      <div className="mb-1.5 flex items-center gap-1.5 text-[12px] text-stone-500">
        <span className={cn('rounded-md px-1.5 py-0.5 text-[12.5px] font-bold', castColor(names, at.name).chip)}>{at.name}</span>の声
      </div>
      {me && <VoicePick voices={voices} value={me.voice} onChange={v => onVoice(at.name, v)} sample={sample} label={`${at.name}の声`} />}
      {names.length > 1 && (
        <>
          <div className="mb-1 mt-2.5 text-[12px] text-stone-500">この札を別の人物に</div>
          <div className="flex flex-wrap gap-1">
            {names.filter(n => n !== at.name).map(n => (
              <button key={n} type="button" onClick={() => onSwitch(n)} className={cn('rounded-md px-2 py-0.5 text-[12.5px] font-bold', castColor(names, n).chip)}>
                {n}
              </button>
            ))}
          </div>
        </>
      )}
      <div className="mt-2 text-[11px] text-stone-400">{shortOf(voices, me?.voice || '')}・札は読み上げません</div>
    </div>
  );
}
