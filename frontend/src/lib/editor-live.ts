// 開いたままのエディターを、読み直さずに新しいプログラムへ入れ替える（2026-12-28 本人「修正した部分がページをリフレッシュ
// しないと反映されないのは嫌。どんな修正でもその場でリアルタイムに」）。
//
// 作品の中身（位置・文字・クリップ）の直しは前からその場で届いていた。届かなかったのは、ダンがエディターに新しい働き
// （文字の横幅など）を足した時で、開いたままの窓は古いプログラムのまま、新しい値を知らずに描いていた。
//
// 今は、窓（一番外のページ）が新しいビルドを見つけると、同じ住所を見えない枠（iframe）の中に開き、再生位置・選択・元に戻す手
// などを渡し、描き終わってから表へ出して、古い方を片付ける（components/production/live-editor-host.tsx）。ここは両側の約束:
//  - registerLivePart: 各画面が「渡す状態・今は替えないでほしい時・描き終わったか・最後の位置合わせ」を登録する
//  - takeLiveState: 新しい側が、古い側から渡された状態を受け取る
//  - window.__danEditorLive: 外のページが読む口。外のページは古いビルドのままのことがあるので、形を変える時は足すだけにする

export const LIVE_FRAME = 'dan-editor-live';

export type LivePart = {
  /** 新しい画面へ渡す状態 */
  save?: () => unknown;
  /** 今は入れ替えないでほしい理由（保存前・引きずっている間・再生中など）。無ければ null */
  blocked?: () => string | null;
  /** 描き終わったか（見えない間に確かめる） */
  ready?: () => boolean;
  /** 表へ出す直前の位置合わせ（送りの位置など） */
  settle?: () => void;
};

export type FocusMark = { sig: string; n: number; start: number | null; end: number | null };

export type EditorLiveApi = {
  build: string;
  lastInput: () => number;
  blocked: () => string | null;
  save: () => Record<string, unknown>;
  ready: () => boolean;
  settle: () => void;
  /** 打った字が残っている欄の中身（新しい画面に同じ字が無ければ入れ替えない） */
  typed: () => string[];
  /** 今ある字の欄の中身の全部 */
  texts: () => string[];
  focusMark: () => FocusMark | null;
  focus: (mark: FocusMark | null) => void;
};

export type LiveWindow = Window & { __danEditorLive?: EditorLiveApi; __danEditorHandoff?: Record<string, unknown> };

const BUILD = process.env.NEXT_PUBLIC_DASHBOARD_BUILD || '';
const parts = new Map<string, LivePart>();
const NOT_TEXT = new Set(['button', 'checkbox', 'radio', 'range', 'color', 'submit', 'file', 'image', 'reset', 'hidden']);

type Field = HTMLInputElement | HTMLTextAreaElement | HTMLElement;
function isField(el: Element | null | undefined): el is Field {
  if (!el) return false;
  if (el.tagName === 'TEXTAREA') return true;
  if (el.tagName === 'INPUT') return !NOT_TEXT.has((el as HTMLInputElement).type);
  return (el as HTMLElement).isContentEditable === true;
}
const textOf = (el: Field) => ('value' in el ? String(el.value) : el.textContent || '');
const sigOf = (el: Field) => [el.tagName, el.getAttribute('type') || '', el.getAttribute('placeholder') || '', el.getAttribute('aria-label') || ''].join('|');
const fieldsOf = () => Array.from(document.querySelectorAll('input,textarea,[contenteditable="true"]')).filter(isField) as Field[];

export function inLiveFrame(): boolean {
  return typeof window !== 'undefined' && window !== window.parent && window.name === LIVE_FRAME;
}

/** 画面の部品が、入れ替えの時の約束を登録する。戻り値で外す */
export function registerLivePart(key: string, part: LivePart): () => void {
  parts.set(key, part);
  return () => { if (parts.get(key) === part) parts.delete(key); };
}

const taken = new Map<string, unknown>();
/** 古い画面から渡された状態（無ければ undefined）。渡す側の窓は片付くので、こちらの窓の物に写して持つ */
export function takeLiveState<T>(key: string): T | undefined {
  if (!inLiveFrame()) return undefined;
  if (taken.has(key)) return taken.get(key) as T;
  let value: unknown;
  try {
    const raw = (window.parent as LiveWindow).__danEditorHandoff?.[key];
    value = raw === undefined ? undefined : structuredClone(raw);
  } catch { value = undefined; }
  taken.set(key, value);
  return value as T | undefined;
}

let lastInput = 0;
let composing = false;
const typedIn = new Set<Field>();

/** この窓の口を出す。戻り値で片付ける */
export function installEditorLive(): () => void {
  const w = window as LiveWindow;
  lastInput = Date.now();
  const touch = () => { lastInput = Date.now(); };
  const move = (e: PointerEvent) => { if (e.buttons) touch(); };
  const input = (e: Event) => { touch(); if (isField(e.target as Element)) typedIn.add(e.target as Field); };
  const compose = () => { composing = true; touch(); };
  const composed = () => { composing = false; touch(); };
  const on: Array<[string, EventListener]> = [
    ['pointerdown', touch], ['pointerup', touch], ['pointermove', move as EventListener], ['keydown', touch], ['wheel', touch], ['drop', touch],
    ['input', input], ['compositionstart', compose], ['compositionend', composed],
  ];
  on.forEach(([k, f]) => window.addEventListener(k, f, { capture: true, passive: true }));
  const api: EditorLiveApi = {
    build: BUILD,
    lastInput: () => lastInput,
    blocked: () => {
      if (composing) return 'composing';
      if (document.fullscreenElement) return 'fullscreen';
      if (Array.from(document.querySelectorAll<HTMLMediaElement>('video,audio')).some((m) => !m.paused && !m.muted && m.volume > 0)) return 'media';
      for (const [key, p] of parts) {
        const why = p.blocked?.();
        if (why) return `${key}:${why}`;
      }
      return null;
    },
    save: () => Object.fromEntries([...parts].filter(([, p]) => p.save).map(([k, p]) => [k, p.save!()])),
    ready: () => parts.size > 0 && [...parts.values()].every((p) => !p.ready || p.ready()),
    settle: () => parts.forEach((p) => p.settle?.()),
    typed: () => {
      const out: string[] = [];
      typedIn.forEach((el) => {
        if (!el.isConnected) { typedIn.delete(el); return; }
        const t = textOf(el);
        if (t.trim()) out.push(t);
      });
      return out;
    },
    texts: () => fieldsOf().map(textOf),
    focusMark: () => {
      const el = document.activeElement;
      if (!isField(el)) return null;
      const sig = sigOf(el);
      let start: number | null = null, end: number | null = null;
      try { start = (el as HTMLInputElement).selectionStart ?? null; end = (el as HTMLInputElement).selectionEnd ?? null; } catch { /* 数字の欄は選択範囲を持たない */ }
      return { sig, n: fieldsOf().filter((f) => sigOf(f) === sig).indexOf(el), start, end };
    },
    focus: (mark) => {
      if (!mark) return;
      const el = fieldsOf().filter((f) => sigOf(f) === mark.sig)[mark.n];
      if (!el) return;
      el.focus({ preventScroll: true });
      if (mark.start != null) { try { (el as HTMLInputElement).setSelectionRange(mark.start, mark.end); } catch { /* 選択範囲の無い欄 */ } }
    },
  };
  w.__danEditorLive = api;
  return () => {
    on.forEach(([k, f]) => window.removeEventListener(k, f, { capture: true }));
    if (w.__danEditorLive === api) delete w.__danEditorLive;
  };
}
