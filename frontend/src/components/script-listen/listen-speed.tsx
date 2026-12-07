'use client';

// 台本室の速さ（12/8 本人「再生の倍速は選択肢を全部ページに書くんじゃなく、タップしたら何倍という選択肢が開いてスライダーで調整できるように」）。
// 下の帯には今の速さのボタン1つだけを置き、押すと上に欄が開いて、スライダーとよく使う速さで選ぶ。台本の見える所を広く取るため。
// 欄は下の帯（relative の入れ物）の真ん中に開く。スマホでボタンの右端に合わせると画面の左にはみ出した。
import { useEffect, useRef, useState } from 'react';
import { ChevronUp } from 'lucide-react';

import { cn } from '@/lib/utils';

export const RATE_MIN = 1;
export const RATE_MAX = 4;   // 11/20 本人「4倍までつけてほしい」
const PRESETS = [1, 1.25, 1.5, 2, 2.5, 3, 4];

export function fmtRate(r: number) {
  return `${Number(r.toFixed(2))}倍`;
}

export function SpeedControl({ rate, onRate }: { rate: number; onRate: (r: number) => void }) {
  const [open, setOpen] = useState(false);
  const boxRef = useRef<HTMLDivElement | null>(null);

  // A press anywhere outside the panel closes it.
  useEffect(() => {
    if (!open) return;
    const away = (e: PointerEvent) => {
      if (boxRef.current && !boxRef.current.contains(e.target as Node)) setOpen(false);
    };
    const esc = (e: KeyboardEvent) => { if (e.key === 'Escape') setOpen(false); };
    document.addEventListener('pointerdown', away, true);
    document.addEventListener('keydown', esc);
    return () => { document.removeEventListener('pointerdown', away, true); document.removeEventListener('keydown', esc); };
  }, [open]);

  return (
    <div ref={boxRef}>
      <button
        type="button"
        data-testid="speed-toggle"
        aria-expanded={open}
        aria-label={`速さ ${fmtRate(rate)}`}
        onMouseDown={e => e.preventDefault()}
        onClick={() => setOpen(v => !v)}
        className={cn(
          'flex items-center gap-0.5 rounded-full border px-2 py-1 text-[13px] font-semibold tabular-nums',
          open ? 'border-amber-600 bg-amber-600 text-white' : 'border-stone-300 bg-white text-stone-700',
        )}
      >
        {fmtRate(rate)}
        <ChevronUp className={cn('h-3.5 w-3.5 transition-transform', !open && 'rotate-180')} />
      </button>
      {open && (
        <div
          data-testid="speed-panel"
          className="absolute bottom-full left-1/2 z-50 mb-3 w-[min(92vw,340px)] -translate-x-1/2 rounded-2xl border border-stone-200 bg-white p-4 shadow-2xl"
        >
          <div className="flex items-baseline justify-between">
            <span className="text-[13px] text-stone-500">速さ</span>
            <span className="text-[22px] font-bold tabular-nums text-amber-700">{fmtRate(rate)}</span>
          </div>
          <input
            type="range"
            aria-label="速さ"
            min={RATE_MIN}
            max={RATE_MAX}
            step={0.05}
            value={rate}
            onChange={e => onRate(Math.round(Number(e.target.value) * 100) / 100)}
            className="mt-3 h-8 w-full accent-amber-600"
          />
          <div className="flex justify-between px-0.5 text-[11px] tabular-nums text-stone-400">
            <span>1</span><span>2</span><span>3</span><span>4</span>
          </div>
          <div className="mt-3 flex flex-wrap justify-center gap-1.5">
            {PRESETS.map(r => (
              <button
                key={r}
                type="button"
                onClick={() => onRate(r)}
                className={cn(
                  'rounded-full border px-2.5 py-1 text-[13px] tabular-nums',
                  Math.abs(r - rate) < 0.001 ? 'border-amber-600 bg-amber-600 text-white' : 'border-stone-300 bg-white text-stone-700',
                )}
              >
                {r}倍
              </button>
            ))}
          </div>
        </div>
      )}
    </div>
  );
}
