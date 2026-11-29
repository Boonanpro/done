'use client';

// 打った長さに合わせて高さが伸びる文字の欄（2026-11-29 本人「画像下の文字は長文入力に対応させてほしい」）。
// 2行の決め打ちだと長い文が欄の中に隠れてスクロールしないと読めなかった。中身が変わるたびに高さを測り直す。
import { forwardRef, useCallback, useLayoutEffect, useRef, type TextareaHTMLAttributes } from 'react';

type Props = TextareaHTMLAttributes<HTMLTextAreaElement> & { minRows?: number };

export const AutoTextarea = forwardRef<HTMLTextAreaElement, Props>(function AutoTextarea({ minRows = 1, value, style, ...rest }, outer) {
  const inner = useRef<HTMLTextAreaElement | null>(null);
  const setRef = useCallback((el: HTMLTextAreaElement | null) => {
    inner.current = el;
    if (typeof outer === 'function') outer(el); else if (outer) outer.current = el;
  }, [outer]);
  const fit = useCallback(() => {
    const el = inner.current;
    if (!el) return;
    el.style.height = 'auto';
    el.style.height = `${el.scrollHeight + 2}px`;
    // 高さの上限（maxHeight）を超えた分だけ欄の中でスクロールする
    el.style.overflowY = el.scrollHeight > el.clientHeight + 2 ? 'auto' : 'hidden';
  }, []);
  useLayoutEffect(fit, [fit, value, style?.fontSize]);
  // 幅が変わると折り返しが変わるので測り直す
  useLayoutEffect(() => {
    const el = inner.current;
    if (!el || typeof ResizeObserver === 'undefined') return;
    let w = el.clientWidth;
    const ro = new ResizeObserver(() => { if (el.clientWidth !== w) { w = el.clientWidth; fit(); } });
    ro.observe(el);
    return () => ro.disconnect();
  }, [fit]);
  return <textarea ref={setRef} rows={minRows} value={value} style={{ overflowY: 'hidden', ...style }} {...rest} />;
});
