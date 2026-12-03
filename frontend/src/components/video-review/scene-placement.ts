import type { CSSProperties } from 'react';
import { motionAt, type MotionKey } from './placement';

export type ScenePlacement = {
  motion_keys?: MotionKey[] | null;
  transform?: { scale: number; x: number; y: number } | null;
  crop?: { top: number; right: number; bottom: number; left: number } | null;
  opacity?: number;
};

// AE text replaces the original full-frame transparent picture. Keep the timeline's
// crop, opacity and clip-relative movement around the editable scene.
export function scenePlacement(clip: ScenePlacement, elapsed: number): CSSProperties {
  const { scale, x, y } = motionAt(clip, elapsed);
  const crop = clip.crop;
  return {
    transform: `translate(${x*100}%, ${y*100}%) scale(${scale})`,
    clipPath: crop ? `inset(${[crop.top,crop.right,crop.bottom,crop.left].map(v=>Math.max(0,Math.min(.95,v))*100+'%').join(' ')})` : undefined,
    opacity: clip.opacity ?? 1,
  };
}
