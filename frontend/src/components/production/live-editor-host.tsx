'use client';

// エディターの窓の一番外。新しいビルドが出たら、読み直さずに中身だけを入れ替える（約束と理由は lib/editor-live.ts）。
// みきさんが触っている間・再生中・通話中・保存前は待ち、手が止まった所で替える。

import { useEffect, useRef, useState, type ReactNode } from 'react';

import { LIVE_FRAME, inLiveFrame, installEditorLive, type LiveWindow } from '@/lib/editor-live';

const CHECK_MS = 4000;
const TICK_MS = 300;
const READY_HOLD_MS = 700;      // 描き終わってから、続けて何も変わらないのを見る長さ
const LOAD_LIMIT_MS = 45_000;
const QUIET_MS = [1200, 3000, 6000, 12_000];   // 途中で触られるたびに、次は長めに待つ

type Trial = { frame: HTMLIFrameElement; build: string; startedAt: number; readyAt: number };

const liveOf = (w: Window | null | undefined) => (w as LiveWindow | null | undefined)?.__danEditorLive;

export function LiveEditorHost({ children }: { children: ReactNode }) {
  const holder = useRef<HTMLDivElement | null>(null);
  const [swapped, setSwapped] = useState(false);
  const [offer, setOffer] = useState(false);   // 自分では替えられない時だけ出すボタン

  useEffect(() => {
    const uninstall = installEditorLive();
    if (inLiveFrame()) return uninstall;   // 入れ替えるのは外の窓の仕事
    let current: HTMLIFrameElement | null = null;
    let trial: Trial | null = null;
    let wanted = '';
    let checkedAt = 0;
    let checking = false;
    let tries = 0;
    let failures = 0;
    let holdUntilInput = 0;   // 打ちかけの字を引き継げなかった時: 次に触られるまで試し直さない
    let notBefore = 0;

    const drop = () => { trial?.frame.remove(); trial = null; delete (window as LiveWindow).__danEditorHandoff; };
    const check = async () => {
      if (checking) return;
      checking = true;
      checkedAt = Date.now();
      try {
        const res = await fetch('/dashboard-build', { cache: 'no-store' });
        if (res.ok) wanted = String(((await res.json()) as { build?: string }).build || '');
      } catch { /* 入れ替えの最中は次で見る */ }
      checking = false;
    };
    const begin = (live: NonNullable<ReturnType<typeof liveOf>>) => {
      (window as LiveWindow).__danEditorHandoff = live.save();
      const frame = document.createElement('iframe');
      frame.name = LIVE_FRAME;
      frame.title = 'ダン 制作';
      frame.allow = 'microphone; camera; fullscreen; clipboard-read; clipboard-write; autoplay; display-capture; screen-wake-lock';
      frame.inert = true;   // 見えない間に、打っている欄を奪わせない
      frame.style.cssText = 'position:fixed;inset:0;width:100%;height:100%;border:0;opacity:0;pointer-events:none;z-index:40';
      frame.src = window.location.href;
      trial = { frame, build: wanted, startedAt: Date.now(), readyAt: 0 };
      holder.current?.appendChild(frame);
    };
    const finish = (t: Trial, live: NonNullable<ReturnType<typeof liveOf>>) => {
      const next = liveOf(t.frame.contentWindow)!;
      const mark = live.focusMark();
      next.settle();
      t.frame.inert = false;
      t.frame.style.opacity = '1';
      t.frame.style.pointerEvents = 'auto';
      t.frame.focus();
      next.focus(mark);
      const old = current;
      current = t.frame;
      trial = null;
      tries = 0; failures = 0; notBefore = 0;
      delete (window as LiveWindow).__danEditorHandoff;
      setOffer(false);
      // 新しい画面が1コマ描かれてから古い方を外す（間に何も無い瞬間を作らない）
      window.setTimeout(() => { old?.remove(); setSwapped(true); }, 120);
    };
    const tick = () => {
      if (document.hidden) return;
      const now = Date.now();
      if (now - checkedAt > CHECK_MS) void check();
      const live = current ? liveOf(current.contentWindow) : liveOf(window);
      if (!live || !live.build || !wanted) return;
      if (wanted === live.build) { if (trial) drop(); return; }
      const touchedAt = live.lastInput();
      if (trial) {
        if (trial.build !== wanted) { drop(); return; }
        if (touchedAt > trial.startedAt || live.blocked()) { drop(); tries += 1; return; }
        const next = liveOf(trial.frame.contentWindow);
        if (!next || !next.ready()) {
          trial.readyAt = 0;
          if (now - trial.startedAt > LOAD_LIMIT_MS) { drop(); failures += 1; notBefore = now + 30_000; if (failures >= 2) setOffer(true); }
          return;
        }
        if (!trial.readyAt) { trial.readyAt = now; return; }
        if (now - trial.readyAt < READY_HOLD_MS) return;
        const has = new Set(next.texts());
        if (live.typed().some((t) => !has.has(t))) { drop(); holdUntilInput = touchedAt; setOffer(true); return; }
        finish(trial, live);
        return;
      }
      if (now < notBefore || (holdUntilInput && touchedAt <= holdUntilInput)) return;
      if (now - touchedAt < QUIET_MS[Math.min(tries, QUIET_MS.length - 1)] || live.blocked()) return;
      holdUntilInput = 0;
      begin(live);
    };
    const timer = window.setInterval(tick, TICK_MS);
    void check();
    const onVisible = () => { if (!document.hidden) void check(); };
    // 窓に戻った時、キーの操作（Space・Ctrl+Z など）が中の画面へ届くように
    const onFocus = () => { if (current && document.activeElement !== current) current.focus(); };
    // チャットからの「この作品を開いて」（lib/open-editor-window.ts）は外の窓に届くので、中へ渡す
    const onMessage = (e: MessageEvent) => {
      if (!current || e.origin !== window.location.origin || e.source === current.contentWindow || e.data?.type !== 'dan-editor-open') return;
      current.contentWindow?.postMessage(e.data, window.location.origin);
    };
    document.addEventListener('visibilitychange', onVisible);
    window.addEventListener('focus', onFocus);
    window.addEventListener('message', onMessage);
    return () => {
      window.clearInterval(timer);
      document.removeEventListener('visibilitychange', onVisible);
      window.removeEventListener('focus', onFocus);
      window.removeEventListener('message', onMessage);
      drop();
      current?.remove();
      uninstall();
    };
  }, []);

  return (
    <>
      {swapped ? null : children}
      <div ref={holder} data-live-editor />
      {offer ? (
        <button
          type="button"
          onClick={() => window.location.reload()}
          className="fixed bottom-4 left-1/2 z-[60] -translate-x-1/2 rounded-full border border-border bg-background px-4 py-2 text-sm shadow-lg hover:bg-muted"
        >
          新しい版があります — 押すと読み直します
        </button>
      ) : null}
    </>
  );
}
