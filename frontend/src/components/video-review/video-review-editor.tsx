'use client';

import { registerLivePart, takeLiveState } from '@/lib/editor-live';
import { type CSSProperties, type ReactNode, useCallback, useEffect, useLayoutEffect, useMemo, useRef, useState, useSyncExternalStore } from 'react';
import { AI_VIDEO_MODELS, aiDurationFor, aiModelFor, aiModelsForLength } from '@/lib/ai-video-models';
import {
  CAPTION_DESIGN_PRESETS,
  CAPTION_FONTS,
  captionFont,
  CAPTION_FONT_FACE_CSS,
  type CaptionAnimation,
  type CaptionDesign,
  type CaptionFontId,
} from './caption-design';
import {
  ArrowLeft,
  Check,
  Eye,
  EyeOff,
  Lock,
  LockOpen,
  Volume2,
  VolumeX,
  ChevronDown,
  ChevronRight,
  Maximize,
  Maximize2,
  Minimize,
  MessageSquare,
  MoreVertical,
  Music2,
  MousePointer2,
  Pause,
  Pencil,
  Play,
  Save,
  Scissors,
  Square,
  Trash2,
  Redo2,
  Undo2,
} from 'lucide-react';
import { toast } from 'sonner';
import { DAN_FILE_DND_TYPE, endDanFileDrag, mediaKindOfName, type DanDragFile } from '@/lib/dan-file-drag';
import { CLIP_KIND_STYLE, ClipBox, type ClipBoxFns, type ClipCommentState, type ClipKind } from './timeline-clip';
import { visualLane } from './lane-order';
import { perfLog } from '@/lib/perf-log';
import { startEditorFeel } from './editor-feel';
import { useCallEditor } from './use-call-editor';
import { TimelineRuler } from './timeline-ruler';
import { FullscreenBar } from './fullscreen-bar';
import { PhoneSeekBar, PhoneSwipeSurface, PhoneTime, PhoneTimeline, createPhoneScrub, type PhoneLane } from './phone-timeline';
import { TimelineXmlDownload } from './timeline-xml-download';
import { EnvatoShelf } from './envato-shelf';
import { SfxPanel, SFX_DND_TYPE, type SfxItem } from './sfx-panel';

import { Button } from '@/components/ui/button';
import { Input } from '@/components/ui/input';
import { Label } from '@/components/ui/label';
import { Textarea } from '@/components/ui/textarea';
import { isSceneClip } from './scene-layer';
import { isRegionEffect, regionLabel } from './region-effect';
import { createZoomPreview, type ZoomPreview } from './zoom-preview';
import { TypographyPanel, type EditableTypography } from './typography-panel';
import { describeClipMention, useClipMentionStore, useEditorPresence } from '@/stores/clip-mention-store';
import { BlendSelect, SceneClipPanel } from './scene-clip-panel';
import { TimelinePreview } from './timeline-preview';
import { MotionPanel } from './motion-panel';
import { isOneForm, motionAt, setKeyAt, sortedKeys, type MotionKey } from './placement';
import { AdobeFontChoices } from './adobe-font-choices';
import { isRetiredFont } from './adobe-fonts';
import { CaptionEditContext, moveWordStyles, styleWords, WordSelection, type WordLook, type WordRange } from './caption-word-edit';
import { CaptionLayer, type RenderCaption } from './caption-layer';
import { applyOwnStep, rebaseSequence, type HistSnapshot, type HistStep } from './undo-history';
import { retimeCaptionCuts } from './caption-cut-timing';
import { closeMainGaps, insertPoints, mainGapAt, mainLayerOf, riderIds, rippleDeleteMain, rippleMoveGroups, rippleTrim } from './ripple-edit';
import { applyRoll, applySlide, applySlip, editPoints, graphicEdge, resizeGraphic, type GraphicEdge, multiTrimMoved, insertBlock, overwriteMoved, resolveFree, selectionRoll, touchingNeighbor, trimRoom, withPartners, type Placement } from './timeline-ops';

/** A form control whose value is a timeline setting (slider, number box, select, checkbox…), not
 *  free text. `typing` = only the ones still being typed into (number boxes). */
function isValueControl(el: Element | EventTarget | null, typing = false): boolean {
  if (!(el instanceof HTMLElement)) return false;
  if (el instanceof HTMLSelectElement) return !typing;
  if (!(el instanceof HTMLInputElement)) return false;
  const t = el.type;
  if (typing) return t === 'number';
  return ['range', 'number', 'checkbox', 'radio', 'color'].includes(t);
}

type Tool = 'select' | 'rect' | 'freehand' | 'marker';
type Intent = 'blur' | 'cut_keep' | 'cut_remove' | 'caption' | 'replace' | 'generate' | 'motion' | 'audio' | 'comment';

type Point = { x: number; y: number };

export type ReviewAnnotation = {
  id: string;
  // clip = 選んだクリップに付けたコメント（data.clip_ids。2026-11-25 本人「ピンはいらない。クリップを選んでコメントして直しの指示を出したい」）
  kind: 'rect' | 'freehand' | 'marker' | 'note' | 'clip';
  intent: Intent | string;
  label?: string | null;
  note?: string | null;
  start: number;
  end?: number | null;
  data: Record<string, unknown>;
  created_at?: string | null;
};

export type SessionPayload = {
  id?: string;
  video_path?: string | null;
  video_url?: string | null;
  duration?: number | null;
  annotations: ReviewAnnotation[];
  sequence?: EditSequence | null;
  updated_at?: string | null;
  // どの版から直したか（サーバーが渡したタイムラインの _rev）。古い画面の保存でもダンの直しを消さない
  base_rev?: string | null;
};

export type SequenceClip = {
  ae_text?: EditableTypography;
  id: string;
  asset_id?: string | null;
  label?: string | null;
  text?: string | null;
  source_start: number;
  source_end: number;
  source_duration?: number | null;
  timeline_start: number;
  timeline_end: number;
  track?: string | null;
  composition?: 'fullscreen' | 'pip' | 'background' | 'overlay' | string | null;
  position?: { x: number; y: number; width: number; height: number } | null;
  shape?: 'rect' | 'circle' | 'rounded' | string | null;  // wipe cutout shape (PiP/overlay)
  role?: 'dialogue' | 'music' | 'sfx' | string | null;
  layer?: number | null;
  type?: string | null;
  link_id?: string | null;   // A/V link: clips sharing a link_id move/trim together
  muted?: boolean | null;
  locked?: boolean | null;
  style?: CaptionStyle | null;  // per-caption styling (color/size/position/outline)
  words?: { text: string; start: number; end: number }[] | null;  // per-word timings for karaoke/typewriter sync
  // Non-destructive source placement inside the clip's box: zoom + pan. null/absent =
  // today's cover look. scale<1 reveals the full source frame (no pixels cropped).
  transform?: { scale: number; x: number; y: number } | null;
  transform_keys?: RenderCaption['transform_keys'];
  /** キーフレーム（クリップの頭からの秒）。あれば transform の代わりにサイズ・左右・上下を動かす */
  motion_keys?: MotionKey[] | null;
  /** 100% の大きさ: cover＝画面いっぱい（既定）/ contain＝画面に収まる */
  fit?: 'cover' | 'contain' | 'stretch' | string | null;
  opacity?: number;
  // Trim the source frame's edges (0-1 fraction of the source). Applied before placement.
  crop?: { top: number; bottom: number; left: number; right: number } | null;
  // Per-clip audio volume multiplier (1 = unchanged).
  volume?: number | null;
  /** 素材を流す速さ（1.08 なら1.08倍速。タイムラインの1秒＝素材の speed 秒）。無ければ 1 */
  speed?: number | null;
  // Opt-in special effects applied to this clip (NLE-style: pick a clip, add an effect).
  // First effect: 'popout' (人物を切り抜いてカードの上辺から飛び出させる). Empty/absent = none.
  effects?: ClipEffect[] | null;
};

// A special effect applied to a single clip. `type` selects the effect; `params` are
// effect-specific knobs. Designed to grow (popout → 環境変更/フィルター…).
export type ClipEffect = {
  type: 'popout' | string;
  params?: Record<string, unknown> | null;
};

type Box = { x: number; y: number; width: number; height: number };
// A generated pop-out is rendered as a FULL-CANVAS alpha .mov, so its clip sits full-frame by
// default and the user then moves/scales/crops it like any overlay. The card geometry it was baked
// with lives in the effect's `params.box` (see popoutBox), independent of that display position.
const POPOUT_FULL_FRAME: Box = { x: 0, y: 0, width: 1, height: 1 };
const POPOUT_DEFAULT_BOX: Box = { x: 0.27, y: 0.835, width: 0.46, height: 0.145 };

// Canvas-extension margins a bake recorded (normalized to the base frame), tolerant of a
// missing/partial server payload.
function asPopoutMargins(m: unknown): { l: number; t: number; r: number; b: number } {
  const v = (m || {}) as Record<string, unknown>;
  return { l: Number(v.l || 0), t: Number(v.t || 0), r: Number(v.r || 0), b: Number(v.b || 0) };
}

// The card geometry a pop-out is (re)generated with — stored on the effect so it's decoupled from
// the clip's live display position (which the user edits freely without triggering a re-bake).
export function popoutBox(clip: { position?: Box | null; effects?: ClipEffect[] | null }): Box {
  const eff = (clip.effects || []).find((e) => e.type === 'popout');
  const b = eff?.params?.box as Box | undefined;
  return b || clip.position || POPOUT_DEFAULT_BOX;
}

// Does this pop-out clip need a (re-)bake? The bake covers a PADDED source window
// (params.bake_start..bake_end, server-decided), so trim/split/move inside the pad never
// re-bakes — only growing past it, changing the canvas format, or a legacy pre-v4 clip
// (no bake window stored → auto-upgrade to the light color+alpha format) does. The display
// position/crop is the user's and never triggers a bake; cache-key hashing lives on the
// server only (the editor stores the key + window the server returns).
export function popoutNeedsBake(
  clip: {
    source_start?: number | null;
    source_end?: number | null;
    effects?: ClipEffect[] | null;
  },
  format: string,
): boolean {
  const eff = (clip.effects || []).find((e) => e.type === 'popout');
  if (!eff) return false;
  const p = (eff.params || {}) as Record<string, unknown>;
  if (!p.overlay_key) return true;
  if (typeof p.bake_start !== 'number' || typeof p.bake_end !== 'number') return true; // legacy → v4
  if (!p.margins) return true; // pre-v5 (limited-range alpha + frame-clipped canvas) → re-bake
  if (Number(p.bake_v || 0) < 6) return true; // pre-v6 (long-GOP = slow boundary activation)
  if (typeof p.baked_format === 'string' && p.baked_format !== format) return true;
  const ss = Number(clip.source_start || 0);
  const se = Number(clip.source_end ?? ss);
  if (ss < p.bake_start - 0.01) return true;
  if (Number.isFinite(se) && se > p.bake_end + 0.01) return true;
  return false;
}

// Per-caption style = the rich CaptionDesign (font / color / gradient / outline / box / shadow /
// motion / position incl. x/y nudge) shared with the renderer, plus `bold` (legacy).
export type CaptionStyle = CaptionDesign & {
  bold?: boolean;
};

// True when the caption's current design matches a preset (for highlighting the active chip).
function captionMatchesPreset(current: CaptionStyle | null | undefined, design: CaptionDesign): boolean {
  const s = (current || {}) as CaptionDesign;
  const keys: (keyof CaptionDesign)[] = ['font', 'color', 'outlineColor', 'outlineWidth', 'outlineOpacity', 'animation'];
  return keys.every((k) => JSON.stringify(s[k] ?? null) === JSON.stringify(design[k] ?? null));
}

const CAPTION_ANIM_OPTIONS: { value: CaptionAnimation; label: string }[] = [
  { value: 'none', label: 'なし' },
  { value: 'pop', label: 'ポップ' },
  { value: 'fade', label: 'フェード' },
  { value: 'slide', label: 'スライド' },
  { value: 'typewriter', label: 'タイプ' },
  { value: 'karaoke', label: 'カラオケ' },
];

type LaneItem = {
  key: string;
  kind: 'clip' | 'annotation';
  itemType: string;
  start: number;
  end: number;
  clip?: SequenceClip;
  annotation?: ReviewAnnotation;
};

/** タイムラインの拡大率のつまみ。動かしている間は見せるだけの値（zoom-preview.ts）で動く。 */
function ZoomSlider({ zoom, max, preview, onZoom, onRelease }: {
  zoom: number;
  max: number;
  preview: ZoomPreview;
  onZoom: (value: number, now: boolean) => void;
  onRelease: () => void;
}) {
  const live = useSyncExternalStore(preview.subscribe, preview.get, () => null);
  const z = live ?? zoom;
  const lm = Math.log(Math.max(1.0001, max));
  return (
    <input
      type="range"
      min={0}
      max={1000}
      step={1}
      // 拡大率は倍々に効くので、つまみは対数で動かす（左端＝全体、右端＝約0.5秒）
      value={Math.round((Math.log(Math.max(1, z)) / lm) * 1000)}
      aria-label="タイムラインズーム"
      onChange={(event) => onZoom(Math.exp((Number(event.target.value) / 1000) * lm), false)}
      onDoubleClick={() => onZoom(1, true)}
      // 離したら本当の拡大率で描き直す。Space が再生に効くよう、つまみから手を離す
      // （つまみに当たったままだと Space・矢印をつまみが受け取る）
      onPointerUp={(event) => { onRelease(); event.currentTarget.blur(); }}
      onMouseUp={(event) => event.currentTarget.blur()}
      onKeyUp={onRelease}
      className="h-1 w-24 cursor-pointer accent-sky-500"
    />
  );
}

/** タイムラインのクリップの種類（色分け）。 */
function laneItemKind(item: LaneItem, asset: { kind?: string | null } | null | undefined): ClipKind {
  const clip = item.clip;
  if (!clip) return 'video';
  if (isSceneClip(clip)) return 'scene';
  if (item.itemType === 'caption') return 'caption';
  if (item.itemType === 'effect') return 'effect';
  if (item.itemType === 'audio') {
    return clip.role === 'music' || clip.role === 'bgm' ? 'bgm' : clip.role === 'sfx' || clip.role === 'se' ? 'se' : 'voice';
  }
  return (clip as { kind?: string }).kind === 'image' || asset?.kind === 'image' ? 'image' : 'video';
}

/** 画面での幅を約19%刻みに切り上げる。ズームを動かしても、刻みをまたいだクリップだけが描き直される。 */
function quantizeWidthPx(px: number): number {
  if (!(px > 0)) return 0;
  return Math.ceil(2 ** (Math.ceil(Math.log2(px) * 4 - 1e-9) / 4));
}

type LaneGroup = { kind: ClipKind; start: number; end: number; items: LaneItem[] };
// これより細いクリップが同じ種類で隙間なく続く所は、1本の帯にまとめて描く
const GROUP_MAX_PX = 3;
const GROUP_GAP_PX = 1.5;

/**
 * 画面で数ピクセルしかないクリップが隣り合って続く所を1本の帯にまとめる（全体表示に近い時、
 * 2,400個のクリップを1つずつ描くとズームのたびに0.3〜0.8秒止まっていた。2026-11-16）。
 * 選んでいる・ダンが触っているクリップはまとめない。帯を押すと、押した所のクリップをつかむ。
 */
function groupLaneItems(
  items: LaneItem[],
  pxPerSec: number,
  canGroup: (item: LaneItem) => boolean,
  kindOf: (item: LaneItem) => ClipKind,
): Array<{ item: LaneItem } | { group: LaneGroup }> {
  if (!(pxPerSec > 0)) return items.map((item) => ({ item }));
  let sorted = true;
  for (let i = 1; i < items.length; i += 1) if (items[i].start < items[i - 1].start) { sorted = false; break; }
  if (!sorted) items = [...items].sort((a, b) => a.start - b.start);
  const out: Array<{ item: LaneItem } | { group: LaneGroup }> = [];
  let run: LaneGroup | null = null;
  const flush = () => {
    if (!run) return;
    if (run.items.length > 1) out.push({ group: run });
    else out.push({ item: run.items[0] });
    run = null;
  };
  for (const item of items) {
    const small = item.kind === 'clip' && (item.end - item.start) * pxPerSec < GROUP_MAX_PX && canGroup(item);
    if (!small) { flush(); out.push({ item }); continue; }
    const kind = kindOf(item);
    const cur = run as LaneGroup | null;
    if (cur && cur.kind === kind && (item.start - cur.end) * pxPerSec < GROUP_GAP_PX && item.start >= cur.start) {
      cur.items.push(item);
      cur.end = Math.max(cur.end, item.end);
    } else {
      flush();
      run = { kind, start: item.start, end: item.end, items: [item] };
    }
  }
  flush();
  return out;
}

type TimelineLane = {
  key: string;
  label: string;
  zone: 'visual' | 'audio';
  layer: number;
  height: number;
  items: LaneItem[];
};

export type EditSequence = {
  _rev?: string;
  frame_rate?: number;
  version?: number;
  format?: string;
  duration?: number;
  /** 段の頭のスイッチ。段の名前（visual-3・audio-0、computeClipLanes の zone-layer）→ 非表示・消音 */
  lane_switches?: LaneSwitches;
  tracks?: Array<{
    id: string;
    type: string;
    label?: string;
    clips?: SequenceClip[];
  }>;
};

export type SequenceAsset = {
  id: string;
  url?: string | null;
  path?: string | null;
  thumbnail_url?: string | null;
  /** クリップに載せる絵の住所（&t=秒 を足すとその所の絵）。無ければサーバーが作る */
  thumb_base?: string | null;
  /** 動画の絵の帯（&m=分 を足すと、その1分を2秒ごとに30コマ並べた1枚） */
  filmstrip_base?: string | null;
  /** 音の波形（1秒に100個の山） */
  peaks_url?: string | null;
  label?: string | null;
  fps?: number | string | null;
  kind?: string | null;
  /** 透明な映像: 見るための写しが「上に色・下に透明度」を縦に重ねた形（stacked）。プレビューが透かして描く */
  alpha?: 'stacked' | null;
  graphic?: boolean;
  metadata?: { width?: number | null; height?: number | null; duration?: number | null } | null;
};

// A drawn region is given a TYPE after you draw it (popover on the shape) — not pre-selected.
// ぼかし = hide it; 生成 = let Dan generate something there; ダンに指示 = free-text instruction.
// 2026-11-14 本人「指示の出し方は、ピンポイントにピンを打つやり方と、クリップを配置・追加するやり方の2種類」:
// 画面に印を付ける指示（ピン・ペン・枠）は「ダンに指示」、区間に映像を入れる指示は「素材の枠」（探して入れる／AIで作る）。
const INTENTS: Array<{ value: Intent; label: string }> = [
  { value: 'blur', label: 'ぼかし' },
  { value: 'comment', label: 'ダンに指示' },
  { value: 'generate', label: '素材の枠' },
];
// 枠を描いた後に選ぶ種類（素材の枠はタイムラインの「＋ 素材の枠」から作る）
const RECT_INTENTS = INTENTS.filter((it) => it.value !== 'generate');

/** 送った指示（ピン・ペン・枠・素材の枠）の進み具合。ダンの作業1つずつ */
type InstrJob = { state: string; label: string; active: boolean; progress?: string | null; result?: string | null };
type InstrData = { job_id?: string; sent_at?: string; mode?: 'find' | 'ai'; model?: string };
function instrJobOf(a: ReviewAnnotation, jobs: Record<string, InstrJob>): InstrJob | null {
  const jid = (a.data as InstrData | undefined)?.job_id;
  if (!jid) return null;
  return jobs[jid] || { state: 'queued', label: '送信済み', active: true };
}
function instrBadge(job: InstrJob | null): string {
  if (!job) return '';
  if (job.active) return job.state === 'running' ? '作業中' : '順番待ち';
  if (job.state === 'completed') return '済み';
  return job.label || '止まった';
}

function fmtTime(value: number | null | undefined): string {
  const seconds = Math.max(0, value || 0);
  const m = Math.floor(seconds / 60);
  const s = seconds - m * 60;
  return `${String(m).padStart(2, '0')}:${s.toFixed(1).padStart(4, '0')}`;
}

function clamp(value: number, min: number, max: number): number {
  return Math.min(max, Math.max(min, value));
}

// 拡大率を範囲に収め、小さい所は細かく・大きい所は粗く丸める（大きい倍率を小数2桁で持たない）
function zoomStep(value: number, max: number): number {
  const v = clamp(value, 1, max);
  return v < 10 ? Number(v.toFixed(2)) : v < 100 ? Number(v.toFixed(1)) : Math.round(v);
}

// Default span of a freshly-drawn clip, anchored AT the playhead (seconds). Short on purpose —
// the user trims from the panel / timeline rather than starting from the whole clip.
const DEFAULT_ANN_SPAN = 3;

// The tracked-blur box position at time t = the nearest sampled frame from track_boxes
// ({"t": [x,y,w,h] normalized}). Lets the preview animate the blur along the moving object.
function trackedBoxAt(
  boxes: Record<string, number[]> | undefined,
  t: number,
): { x: number; y: number; width: number; height: number } | null {
  if (!boxes) return null;
  const keys = Object.keys(boxes);
  if (keys.length === 0) return null;
  let bestK = keys[0];
  let bestD = Infinity;
  for (const k of keys) {
    const d = Math.abs(Number(k) - t);
    if (d < bestD) { bestD = d; bestK = k; }
  }
  const b = boxes[bestK];
  if (!b || b.length < 4) return null;
  return { x: b[0], y: b[1], width: b[2], height: b[3] };
}

type Keyframe = { t: number; x: number; y: number; width: number; height: number };

// The blur box at time t, LINEARLY interpolated between the surrounding manual keyframes (DaVinci
// style — the user sets a few, the box glides between them). Before the first / after the last
// keyframe the box holds that end value.
function keyframeBoxAt(
  keyframes: Keyframe[] | undefined,
  t: number,
): { x: number; y: number; width: number; height: number } | null {
  if (!keyframes || keyframes.length === 0) return null;
  const ks = [...keyframes].sort((a, b) => a.t - b.t);
  if (t <= ks[0].t) return { x: ks[0].x, y: ks[0].y, width: ks[0].width, height: ks[0].height };
  const last = ks[ks.length - 1];
  if (t >= last.t) return { x: last.x, y: last.y, width: last.width, height: last.height };
  let k0 = ks[0];
  let k1 = ks[ks.length - 1];
  for (let i = 0; i < ks.length - 1; i += 1) {
    if (t >= ks[i].t && t <= ks[i + 1].t) { k0 = ks[i]; k1 = ks[i + 1]; break; }
  }
  const span = k1.t - k0.t || 1;
  const f = (t - k0.t) / span;
  return {
    x: k0.x + (k1.x - k0.x) * f,
    y: k0.y + (k1.y - k0.y) * f,
    width: k0.width + (k1.width - k0.width) * f,
    height: k0.height + (k1.height - k0.height) * f,
  };
}

// Serialization-stable signature of a value: sorts object keys and rounds numbers so the
// SAME logical sequence compares equal even after a backend round-trip reorders keys or
// reformats numbers (2 -> 2.0). Used to tell an autosave echo (skip) from a genuine new
// baseline (load + reset undo history).
function canonicalize(value: unknown): unknown {
  if (Array.isArray(value)) return value.map(canonicalize);
  if (value && typeof value === 'object') {
    const out: Record<string, unknown> = {};
    for (const k of Object.keys(value as Record<string, unknown>).sort()) out[k] = canonicalize((value as Record<string, unknown>)[k]);
    return out;
  }
  if (typeof value === 'number') return Math.round(value * 1000) / 1000;
  return value;
}
// 同じ値の比べ直しは、物（オブジェクト）ごとに1回だけ数える。作品の中身はどこでも書き換えずに新しい物を作るので、
// 同じ物なら同じ印になる。2,000クリップを超える作品では1回の計算が数十ミリ秒かかり、ダンが1回保存するたびに
// 同じ中身を5〜6回数え直して、そのぶん画面が止まっていた（2026-11-16）。
const seqSigCache = new WeakMap<object, string>();
const EMPTY_ASSETS: SequenceAsset[] = [];
function seqSig(seq: unknown): string {
  if (seq && typeof seq === 'object') {
    const hit = seqSigCache.get(seq);
    if (hit !== undefined) return hit;
    // _rev はサーバーが付ける版の印で、中身ではない（同じ中身なら同じ印に）
    const body = !Array.isArray(seq) && '_rev' in (seq as Record<string, unknown>)
      ? Object.fromEntries(Object.entries(seq as Record<string, unknown>).filter(([k]) => k !== '_rev'))
      : seq;
    const sig = JSON.stringify(canonicalize(body));
    seqSigCache.set(seq, sig);
    return sig;
  }
  return JSON.stringify(canonicalize(seq ?? null));
}

// タイムラインで dt 秒進んだ時に、素材の中で何秒進むか。速さ（0.55 ならゆっくり）を掛け、止め絵は進まない。
// 切る・止め絵を挟む・重ねて上書きする・つながった音声を合わせる時に使う（2026-11-25: 速さを掛けずに
// 切ったので、0.55倍のクリップの後ろ半分が素材の終わりより先を指し、1分36秒の再生が毎回6秒止まった）。
function sourceAdvance(c: { source_start?: number | null; source_end?: number | null; speed?: number | null }, dt: number): number {
  const ss = Number(c.source_start || 0);
  if (c.source_end != null && Number(c.source_end) <= ss) return 0;
  const sp = Number(c.speed);
  return dt * (Number.isFinite(sp) && sp > 0 ? sp : 1);
}

function makeId(): string {
  return `ann_${Date.now().toString(36)}_${Math.random().toString(36).slice(2, 8)}`;
}

// dataTransfer key for dragging a source asset from the material list onto the timeline.
// Keep in sync with the producer (production-workspace.tsx).
const ASSET_DND_TYPE = 'application/x-dan-asset';
// Fallback clip length (s) when a dropped asset has no known duration.
const DROP_DEFAULT_LEN = 5;

type TimelineDrag = {
  id: string;
  mode: 'move' | 'start' | 'end';
  startClientX: number;
  originalStart: number;
  originalEnd: number;
};

type PendingTimelineDrag = {
  mode: 'move' | 'start' | 'end';
  startClientX: number;
  originalStart: number;
  originalEnd: number;
};

type SequenceClipDrag = {
  id: string;
  mode: 'start' | 'end' | 'move';
  startClientX: number;
  startClientY: number;
  zone: 'visual' | 'audio';
  originalLayer: number;
  originalTimelineStart: number;
  originalTimelineEnd: number;
  originalSourceStart: number;
  originalSourceEnd: number;
};

/** 写したクリップ（コピー・切り取り）。main = 写した時にメインの段にあった物（割り込んで貼る時の目安）。 */
type ClipClipboard = {
  clips: Array<{ clip: SequenceClip; trackId: string; trackType: string; zone: 'visual' | 'audio'; layer: number; rider?: boolean; main?: boolean }>;
  annotations: ReviewAnnotation[];
  origin: number;
  end: number;
} | null;

/** 写しを置く時に合わせる所。メインの映像を写していればその頭と終わり（乗っている字幕が少し前から始まっていても、
 *  メインの映像を赤線・つなぎ目にぴったり置く）、無ければ写した物全体。 */
function clipboardAnchor(src: NonNullable<ClipClipboard>): { origin: number; end: number } {
  const mains = src.clips.filter((x) => x.main);
  if (!mains.length) return { origin: src.origin, end: src.end };
  return { origin: Math.min(...mains.map((x) => x.clip.timeline_start)), end: Math.max(...mains.map((x) => x.clip.timeline_end)) };
}

type DraftAnnotation = Omit<ReviewAnnotation, 'id' | 'created_at'>;

function trackForIntent(intent: string): 'audio' | 'visual' {
  return intent === 'audio' ? 'audio' : 'visual';
}

function audioRoleLabel(role?: string | null): string {
  switch (role) {
    case 'dialogue':
      return '台詞';
    case 'music':
      return 'BGM';
    case 'sfx':
      return 'SE';
    default:
      return '音声';
  }
}

export type ClipLane = { zone: 'visual' | 'audio'; layer: number };

/** The lane (zone + layer) every clip is SHOWN on. The single rule for drawing the lanes, picking
 *  a drag's start lane, deciding which neighbours a move overwrites and what a ripple delete
 *  closes up — these used to each have their own fallback (`layer ?? 0`), so a clip without its
 *  own layer was on one lane on screen and another lane for the overwrite: moving the BGM wiped
 *  every voice and SE clip shown on the other audio lanes.
 *  Visual: own layer, else the lane's place in the stack (same as the preview and export).
 *  Audio: own layer, else packed by role (voice, then SE, then BGM/music, then the rest) onto the
 *  lowest lane where it overlaps nothing, so overlapping clips never share a lane (a lane with
 *  overlaps hides the clips underneath and they can't be grabbed). Audio lanes don't change the
 *  mix, so packing changes nothing in the output. */
export function computeClipLanes(tracks: Array<{ type?: string | null; clips?: SequenceClip[] | null }>, displaced?: Map<string, number>): Map<string, ClipLane> {
  const out = new Map<string, ClipLane>();
  let visualIndex = -1;
  const audioPending: Array<{ clip: SequenceClip; group: number; order: number }> = [];
  const audioBusy = new Map<number, Array<[number, number]>>();
  const occupy = (layer: number, a: number, b: number) => {
    if (!audioBusy.has(layer)) audioBusy.set(layer, []);
    audioBusy.get(layer)!.push([a, b]);
  };
  const free = (layer: number, a: number, b: number) =>
    !(audioBusy.get(layer) || []).some(([x, y]) => b > x + 0.001 && a < y - 0.001);
  let order = 0;
  for (const track of tracks) {
    if (track.type !== 'audio') visualIndex += 1;
    for (const clip of track.clips || []) {
      if (clip.id == null) continue;
      const id = String(clip.id);
      if (track.type === 'audio') {
        if (Number.isFinite(clip.layer as number)) {
          out.set(id, { zone: 'audio', layer: Number(clip.layer) });
          occupy(Number(clip.layer), clip.timeline_start, clip.timeline_end);
        } else {
          const role = String(clip.role || '');
          const group = !role || role === 'dialogue' || role === 'voice' ? 0 : role === 'sfx' || role === 'se' ? 1 : role === 'music' || role === 'bgm' ? 2 : 3;
          audioPending.push({ clip, group, order: order++ });
        }
        continue;
      }
      out.set(id, { zone: 'visual', layer: visualLane(track.type, clip, visualIndex) });
    }
  }
  audioPending.sort((a, b) => a.group - b.group || a.clip.timeline_start - b.clip.timeline_start || a.order - b.order);
  let floor = 0;
  let group = -1;
  let groupTop = -1;
  for (const { clip, group: g } of audioPending) {
    if (g !== group) { if (groupTop >= 0) floor = groupTop + 1; group = g; groupTop = -1; }
    let layer = floor;
    while (!free(layer, clip.timeline_start, clip.timeline_end)) layer += 1;
    occupy(layer, clip.timeline_start, clip.timeline_end);
    groupTop = Math.max(groupTop, layer);
    out.set(String(clip.id), { zone: 'audio', layer });
  }
  // Split a colliding layer within its own stacking band, so a caption never
  // crosses an unrelated foreground graphic. Audio and picture lanes are independent.
  for (const zone of ['visual', 'audio'] as const) {
    const groups = new Map<number, SequenceClip[]>();
    for (const t of tracks) for (const c of t.clips || []) {
      const lane = out.get(String(c.id));
      if (lane?.zone !== zone) continue;
      if (!groups.has(lane.layer)) groups.set(lane.layer, []);
      groups.get(lane.layer)!.push(c);
    }
    const levels = [...groups.keys()].sort((a, b) => a - b);
    levels.forEach((level, i) => {
      const rows: { end: number; clips: SequenceClip[] }[] = [];
      for (const c of groups.get(level)!.sort((a, b) => a.timeline_start - b.timeline_start)) {
        let row = rows.find(r => c.timeline_start >= r.end - 0.001);
        if (!row) { row = { end: -Infinity, clips: [] }; rows.push(row); }
        row.clips.push(c);
        row.end = c.timeline_end;
      }
      const step = Math.min(1, ((levels[i + 1] ?? Infinity) - level) / rows.length);
      rows.forEach((row, j) => {
        if (!j) return;
        const layer = level + j * step;
        for (const c of row.clips) {
          out.set(String(c.id), { zone, layer });
          displaced?.set(String(c.id), layer);
        }
      });
    });
  }
  return out;
}

export type LaneSwitches = Record<string, { hidden?: boolean; muted?: boolean; locked?: boolean }>;

/** その段が切ってあるか（映像の段は非表示、音声の段は消音）。 */
export function laneSwitchedOff(sw: LaneSwitches | null | undefined, key: string): boolean {
  const v = sw?.[key];
  if (!v) return false;
  return key.startsWith('visual-') ? !!v.hidden : key.startsWith('audio-') ? !!v.muted : false;
}

/** 切った段のクリップを抜いた写し（プレビューに渡す）。書き出しも同じ決め方で抜く（app/services/lane_switches.py）。
 *  2026-11-17 本人「プレミアやダヴィンチのように、段ごとに表示・非表示、音を出す・出さないのボタンを」。 */
export function dropSwitchedOff<T extends EditSequence | null | undefined>(seq: T): T {
  const sw = seq?.lane_switches;
  if (!seq) return seq;
  const displaced = new Map<string, number>();
  const lanes = computeClipLanes(seq.tracks || [], displaced);
  if (!displaced.size && !Object.keys(sw || {}).some(k => laneSwitchedOff(sw, k))) return seq;
  const off = (c: SequenceClip) => {
    const lane = c.id != null ? lanes.get(String(c.id)) : undefined;
    return !!lane && laneSwitchedOff(sw, `${lane.zone}-${lane.layer}`);
  };
  return { ...seq, tracks: (seq.tracks || []).map((t) => ({ ...t, clips: (t.clips || []).filter((c) => !off(c)).map(c =>
    displaced.has(String(c.id)) ? { ...c, layer: displaced.get(String(c.id)) } : c) })) } as T;
}

/** まとめて動かすクリップの新しい段。shift の段（zone）にあるクリップを、段の並び（layers は小さい順）の中で
 *  同じ段数だけずらす。並びの外へ出る分は上（下）に新しい段を足す。下は一番下の段で止め、まとめた形を崩さない。
 *  ずらさないクリップは null。 */
export function blockLaneShift(
  lanes: Array<ClipLane | undefined>,
  shift?: { zone: 'visual' | 'audio'; steps: number; layers: number[] },
): Array<number | null> {
  if (!shift || !shift.steps || !shift.layers.length) return lanes.map(() => null);
  const L = shift.layers;
  const idxs = lanes.map((l) => (l && l.zone === shift.zone ? L.indexOf(l.layer) : -1));
  const present = idxs.filter((i) => i >= 0);
  if (!present.length) return lanes.map(() => null);
  const steps = Math.max(shift.steps, -Math.min(...present));
  if (!steps) return lanes.map(() => null);
  const top = L[L.length - 1];
  return idxs.map((i) => {
    if (i < 0) return null;
    const j = i + steps;
    return j < L.length ? L[j] : top + (j - (L.length - 1));
  });
}

/** 画面のプログラムが替わる時に、前の画面から渡す物 */
type TimelineCarry = {
  time: number; zoom: number; scroll: [number, number] | null;
  selectedId: string | null; selectedIds: string[]; clipId: string | null; clipIds: string[];
  tool: Tool; timelineTool: 'select' | 'razor' | 'roll' | 'slip' | 'slide'; snap: boolean; link: boolean;
  lanes: { visual: number; audio: number }; rate: number; past: HistStep[]; future: HistStep[];
};

const laneKeyOf = (lanes: Map<string, ClipLane>, id: string, layer?: number) => {
  const l = lanes.get(String(id));
  return `${l?.zone || 'visual'}#${layer ?? l?.layer ?? 0}`;
};

function itemTypeBadge(itemType: string): string {
  switch (itemType) {
    case 'video':
      return '動画';
    case 'caption':
      return 'テロップ';
    case 'effect':
      return '効果';
    case 'audio':
      return '音声';
    default:
      return INTENTS.find((it) => it.value === itemType)?.label || itemType;
  }
}

function laneColor(intent: string, selected: boolean): string {
  if (selected) return 'border-yellow-300 bg-yellow-300/80 text-black';
  if (intent === 'blur') return 'border-sky-300 bg-sky-500/55 text-white';
  if (intent === 'cut_keep') return 'border-emerald-300 bg-emerald-500/55 text-white';
  if (intent === 'cut_remove') return 'border-red-300 bg-red-500/55 text-white';
  if (intent === 'caption') return 'border-violet-300 bg-violet-500/55 text-white';
  if (intent === 'replace' || intent === 'generate' || intent === 'motion') return 'border-amber-300 bg-amber-500/60 text-black';
  if (intent === 'audio') return 'border-lime-300 bg-lime-500/55 text-black';
  return 'border-zinc-300 bg-zinc-500/55 text-white';
}

function parseFps(value: unknown): number | null {
  if (typeof value === 'number' && Number.isFinite(value) && value > 0) return value;
  if (typeof value !== 'string') return null;
  const trimmed = value.trim();
  if (!trimmed) return null;
  if (trimmed.includes('/')) {
    const [num, den] = trimmed.split('/').map(Number);
    if (Number.isFinite(num) && Number.isFinite(den) && den > 0) return num / den;
    return null;
  }
  const parsed = Number(trimmed);
  return Number.isFinite(parsed) && parsed > 0 ? parsed : null;
}


// スマホの速さ: ×1〜×5 を0.1刻みのつまみで。よく使う速さはつまみの上の札でも選べる
// （2026-11-19 本人「最大10倍。音声のピッチを変えず」→「10倍を消して4倍を追加。1〜5倍をスライダーで0.1単位」「×2で表現」）
const PHONE_RATES = [1, 1.5, 2, 3, 4, 5];
const PHONE_RATE_MIN = 1;
const PHONE_RATE_MAX = 5;
const roundRate = (r: number) => Math.min(PHONE_RATE_MAX, Math.max(PHONE_RATE_MIN, Math.round(r * 10) / 10));
// 速さの見せ方は「×2」「×1.3」（本人「倍ではなく×2とかで」）
const rateText = (r: number) => `×${Math.round(r * 10) / 10}`;
// 長押しと見なすまでの時間と、指を何px動かすと0.1変わるか（×1→×5 で約240px）
const RATE_HOLD_MS = 350;
const RATE_SLIDE_PX = 6;

const DAN_HANDS_CSS = `
/* 動かすのはダンが触っているクリップだけ。全部のクリップに効く印を段の外枠に付け外しすると、
   2,000個を超えるクリップの見た目を毎回計算し直して画面が止まっていた（2026-11-16）。 */
.dan-touch { box-shadow: 0 0 0 2px #38bdf8, 0 0 14px 3px rgba(56,189,248,.65); z-index: 5; transition: left .45s cubic-bezier(.2,.8,.2,1), width .45s cubic-bezier(.2,.8,.2,1); }
@keyframes dan-appear { from { transform: scaleX(0); opacity: 0; } to { transform: scaleX(1); opacity: 1; } }
.dan-appear { animation: dan-appear .45s cubic-bezier(.2,.8,.2,1); transform-origin: left center; }
@keyframes dan-vanish { to { transform: scaleY(.15); opacity: 0; } }
.dan-vanish { animation: dan-vanish .35s ease-in forwards; }
.dan-hand { transition: left .42s cubic-bezier(.3,.7,.2,1), top .42s cubic-bezier(.3,.7,.2,1), opacity .3s; }
@keyframes dan-glow { 0%, 100% { opacity: .55; } 50% { opacity: 1; } }
.dan-glow { animation: dan-glow 1.6s ease-in-out infinite; transition: left .35s ease, top .35s ease; }
`;

// ---- Dan's published steps (edit feed) → a replay the eye can follow ----
type DanChange = {
  clip_id: string;
  removed?: boolean;
  before?: Record<string, unknown>;
  after?: Record<string, unknown>;
};
type DanFeedEntry = { n: number; t?: number; tool?: string | null; changes: DanChange[] };
type ShownClip = Record<string, unknown>;

/** clip id → clip fields + `lane` (track index), the same shape the server diff uses. */
function clipStateMap(seq: EditSequence): Map<string, ShownClip> {
  const m = new Map<string, ShownClip>();
  (seq.tracks || []).forEach((t, lane) => {
    for (const c of t.clips || []) if (c.id != null) m.set(String(c.id), { ...c, lane });
  });
  return m;
}

const TIME_KEYS = new Set(['timeline_start', 'timeline_end']);
/** A clip only slid along time (start and end moved by the same amount): a knock-on of a cut/insert. */
function isShiftOnly(c: DanChange): boolean {
  if (c.removed || !c.before || !c.after) return false;
  const keys = Object.keys(c.after);
  if (!keys.length || !keys.every((k) => TIME_KEYS.has(k))) return false;
  const ds = Number(c.after.timeline_start) - Number(c.before.timeline_start);
  const de = Number(c.after.timeline_end) - Number(c.before.timeline_end);
  return Number.isFinite(ds) && Number.isFinite(de) && Math.abs(ds - de) < 1e-3;
}

/** One published step can touch many clips. Show the meaningful ones one by one (linked A/V
 *  together), and clips that merely slid because of a cut/insert all at once at the end. */
function buildDanSteps(entries: DanFeedEntry[], start: EditSequence): DanChange[][] {
  const link = new Map<string, string>();
  for (const t of start.tracks || []) for (const c of t.clips || []) if (c.link_id) link.set(String(c.id), String(c.link_id));
  const steps: DanChange[][] = [];
  for (const e of entries) {
    const changes = e.changes || [];
    const shifts = changes.length > 3 ? changes.filter(isShiftOnly) : [];
    const shiftIds = new Set(shifts.map((c) => c.clip_id));
    const main = changes.filter((c) => !shiftIds.has(c.clip_id));
    const groups = new Map<string, DanChange[]>();
    for (const c of main) {
      const lid = (c.after?.link_id as string) || (c.before?.link_id as string) || link.get(String(c.clip_id));
      const key = lid ? `link:${lid}` : `clip:${c.clip_id}`;
      groups.set(key, [...(groups.get(key) || []), c]);
    }
    let own = Array.from(groups.values()).sort((a, b) => danStart(a) - danStart(b));
    if (own.length > 10) {
      const size = Math.ceil(own.length / 10);
      const merged: DanChange[][] = [];
      for (let i = 0; i < own.length; i += size) merged.push(own.slice(i, i + size).flat());
      own = merged;
    }
    steps.push(...own);
    if (shifts.length) steps.push(shifts);
  }
  return steps;
}

function danStart(step: DanChange[]): number {
  let t = Infinity;
  for (const c of step) {
    const v = Number(c.after?.timeline_start ?? c.before?.timeline_start);
    if (Number.isFinite(v)) t = Math.min(t, v);
  }
  return t;
}

/** The sequence as it looks part-way through the replay: final track layout and top-level fields,
 *  clips as shown so far (each on its lane, in time order). */
function assembleDanSequence(shown: Map<string, ShownClip>, start: EditSequence, final: EditSequence): EditSequence {
  const startTracks = start.tracks || [];
  const finalTracks = final.tracks || [];
  const n = Math.max(finalTracks.length, startTracks.length);
  const tracks = Array.from({ length: n }, (_, i) => ({ ...(finalTracks[i] || startTracks[i]), clips: [] as SequenceClip[] }));
  for (const c of shown.values()) {
    const lane = Number(c.lane);
    const tr = tracks[Number.isInteger(lane) && lane >= 0 && lane < n ? lane : 0];
    if (!tr) continue;
    const { lane: _lane, ...clip } = c;
    void _lane;
    tr.clips.push(clip as unknown as SequenceClip);
  }
  for (const tr of tracks) tr.clips.sort((a, b) => Number(a.timeline_start || 0) - Number(b.timeline_start || 0));
  return { ...final, tracks };
}

export function VideoReviewEditor({
  initialPath,
  initialUrl,
  initialThumbnailUrl,
  initialFps,
  initialAnnotations,
  initialSequence,
  sequenceAssets,
  titleSourceForAsset,
  compact = false,
  embedded = false,
  onBack,
  onSaveTimeline,
  onSyncCaptionAudio,
  onTrackBlur,
  onExecuteClip,
  onGenerateClip,
  onExecute,
  sidePanelTop,
  headerTools,
  phoneChat,
  roomId,
  contentId,
  onExternalEdit,
  title,
}: {
  /** 作品の題（制作の窓では上に出す） */
  title?: string;
  roomId?: string;
  /** With roomId: Dan's published steps on this content are replayed as visible motion. */
  contentId?: string;
  /** Called when Dan's steps arrive, so the parent reloads assets Dan may have added. */
  onExternalEdit?: () => void | Promise<void>;
  initialPath?: string;
  initialUrl?: string;
  initialThumbnailUrl?: string;
  initialFps?: number | string | null;
  initialAnnotations?: ReviewAnnotation[];
  initialSequence?: EditSequence | null;
  sequenceAssets?: SequenceAsset[];
  titleSourceForAsset?: (id: string) => {
    ae_text?: EditableTypography;
    ae_scene?: Record<string, unknown>;
    envato?: Record<string, unknown>;
  } | undefined;
  /** スマホの形: 映像を横幅いっぱい（横持ちでは画面いっぱい）に出し、指で左右に送る細いタイムラインと会話の欄だけにする */
  compact?: boolean;
  embedded?: boolean;
  onBack?: () => void;
  onSaveTimeline?: (payload: SessionPayload) => void | Promise<void>;
  onSyncCaptionAudio?: (captionIds: string[]) => Promise<Record<string, { text: string; start: number; end: number }[]>>;
  onTrackBlur?: (box: { x: number; y: number; width: number; height: number }, anchor: number, scanStart: number, scanEnd: number) => Promise<{ boxes: Record<string, number[]>; text?: string; t_start?: number | null; t_end?: number | null; found?: boolean }>;
  onExecuteClip?: (annotation: ReviewAnnotation) => void | boolean | Promise<void | boolean>;
  /** A pen annotation marked 「生成」 creates an editable video clip immediately. */
  onGenerateClip?: (annotation: ReviewAnnotation) => void | boolean | Promise<void | boolean>;
  onExecute?: (payload: SessionPayload) => void | Promise<void>;
  sidePanelTop?: ReactNode;
  /** 上のボタンの並びに置く物（例: 使用素材）。スマホではメニューの中に出す（2026-11-17 本人「使用素材はプレビューに被せると邪魔」）。 */
  headerTools?: ReactNode;
  /** スマホの形で、タイムラインと入れ替えて（横持ちでは右に重ねて）出す会話の欄 */
  phoneChat?: ((lead: ReactNode) => ReactNode) | null;
}) {
  const stageRef = useRef<HTMLDivElement | null>(null);
  const timelineRef = useRef<HTMLDivElement | null>(null);
  const timelineScrollRef = useRef<HTMLDivElement | null>(null);
  // クリップ・モザイク・書きかけの枠を引きずる間に、タイムラインが横に流れた分（px）。端に寄せて流れた時
  // （下の「端で流す」）も、ホイールで動かした時も、つかんだ物がカーソルの下に残るように、引きずった量に足す。
  const dragScrollBaseRef = useRef<{ left: number; top: number } | null>(null);
  const dragScrollDx = () => {
    const sc = timelineScrollRef.current;
    const base = dragScrollBaseRef.current;
    return sc && base ? sc.scrollLeft - base.left : 0;
  };

  // Desktop shell (WebView2) integration. When hosted in the native shell, the GES engine
  // composites the real video OVER this stage, so we skip the WebCodecs preview here (avoids the
  // browser decode/OOM that motivated the desktop app) and just report the stage rect (device px)
  // for the shell to align the native video. No effect on the normal web app (chrome.webview absent).
  const nativeShell =
    typeof window !== 'undefined' &&
    !!(window as unknown as { chrome?: { webview?: unknown } }).chrome?.webview;
  const nativeSend = useCallback((o: Record<string, unknown>) => {
    (window as unknown as { chrome?: { webview?: { postMessage(m: string): void } } }).chrome?.webview?.postMessage(
      JSON.stringify(o),
    );
  }, []);
  // Native shell: mark <html> so the page background goes transparent (globals.css) and the native
  // video (composited below the WebView) shows through the transparent preview area.
  useEffect(() => {
    if (!nativeShell) return;
    document.documentElement.classList.add('native-shell');
    return () => document.documentElement.classList.remove('native-shell');
  }, [nativeShell]);
  useEffect(() => {
    if (!nativeShell) return;
    const wv = (window as unknown as { chrome?: { webview?: { postMessage(m: string): void } } }).chrome?.webview;
    const post = () => {
      const el = stageRef.current;
      if (!el || !wv) return;
      const r = el.getBoundingClientRect();
      const d = window.devicePixelRatio || 1;
      setStageCssW(r.width); // CSS-px stage width → scales the HTML CaptionLayer over the video
      wv.postMessage(
        JSON.stringify({
          x: Math.round(r.left * d),
          y: Math.round(r.top * d),
          w: Math.round(r.width * d),
          h: Math.round(r.height * d),
        }),
      );
    };
    post();
    const id = window.setInterval(post, 200);
    window.addEventListener('resize', post);
    const ro = new ResizeObserver(post);
    if (stageRef.current) ro.observe(stageRef.current);
    return () => {
      window.clearInterval(id);
      window.removeEventListener('resize', post);
      ro.disconnect();
      // leaving the editor → pause the engine (so audio doesn't keep playing on the list page)
      // and push the native video offscreen so it doesn't linger on other pages.
      wv?.postMessage(JSON.stringify({ cmd: 'pause' }));
      wv?.postMessage(JSON.stringify({ x: -10000, y: -10000, w: 1, h: 1 }));
    };
  }, [nativeShell]);
  // Unified undo/redo of the OWNER's edits: each step keeps the {annotations, sequence} state
  // before and after one burst (a drag, a slider sweep coalesce into one step), so Ctrl+Z steps
  // back through clip moves/cuts/deletes AND annotation changes in order. Dan's edits are not
  // steps and never clear the stacks: undo reverts only what the owner changed, on top of the
  // timeline as it is now (undo-history.ts), like a shared document.
  type HistEntry = HistSnapshot;
  const histPastRef = useRef<HistStep[]>([]);
  const histFutureRef = useRef<HistStep[]>([]);
  const histPrevRef = useRef<HistEntry | null>(null);   // last observed state (baseline for the next diff)
  const histCheckpointRef = useRef<HistEntry | null>(null); // pre-burst state pending a coalesced push
  const histTimerRef = useRef<ReturnType<typeof setTimeout> | null>(null);
  // Close the open burst of owner edits into one undo step (before = state when the burst began,
  // after = the latest state the owner made). Called when the coalesce window ends, before
  // undo/redo, and before a change from Dan is adopted, so the step holds only the owner's edits.
  const closeOwnBurst = () => {
    if (histTimerRef.current) { clearTimeout(histTimerRef.current); histTimerRef.current = null; }
    const before = histCheckpointRef.current;
    const after = histPrevRef.current;
    histCheckpointRef.current = null;
    if (!before || !after) return;
    if (before.annotations === after.annotations && before.sequence === after.sequence) return;
    histPastRef.current = [...histPastRef.current.slice(-79), { before, after }];
    histFutureRef.current = [];
  };
  // Another video in the same editor: the owner's steps belong to the previous one.
  useEffect(() => {
    histPastRef.current = [];
    histFutureRef.current = [];
  }, [contentId]);
  // Right-drag rubber-band selection over the timeline (left-drag is reserved for scrub/move).
  const [marquee, setMarquee] = useState<{ x0: number; y0: number; x1: number; y1: number } | null>(null);
  const marqueeStartRef = useRef<{ x: number; y: number } | null>(null);
  // True when the current right-press became a DRAG (marquee select) — used to suppress the
  // right-click context menu so a right-drag over a clip range-selects instead of opening the menu.
  const rightDragRef = useRef(false);
  // Right-click context menu for a video clip (静止画生成 etc). null = closed.
  const [clipMenu, setClipMenu] = useState<{ x: number; y: number; clip: SequenceClip } | null>(null);
  // Live ghost of a material being dragged over the timeline (before it's dropped).
  const [dropPreview, setDropPreview] = useState<{ zone: 'visual' | 'audio'; layer: number; start: number; len: number } | null>(null);
  const [videoPath, setVideoPath] = useState(initialPath || '');
  const [videoUrl, setVideoUrl] = useState(initialUrl || '');
  const [duration] = useState(0);
  const [currentTime, setCurrentTime] = useState(0);
  // 利用者が再生位置を動かすたびに増える。プレビューは再生中でもこれを見て新しい位置から続ける。
  const [seekRev, setSeekRev] = useState(0);
  const [tool, setTool] = useState<Tool>('select');
  const [annotations, setAnnotations] = useState<ReviewAnnotation[]>(initialAnnotations || []);
  const [editSequence, setEditSequence] = useState<EditSequence | null>(initialSequence || null);
  // Native shell: mirror the WHOLE timeline to the GES engine on any edit (robust — covers
  // move/trim/split/delete/link/ripple uniformly, no per-op mapping). Debounced so rapid drags
  // Serialize the sequence into the native engine's clip list. `cropOverride` lets a live drag
  // (crop slider) preview a clip's new crop WITHOUT touching the heavy editSequence state — we send
  // the engine an already-patched list so it does its cheap in-place update, and the 324-clip React
  // editor never re-renders during the drag (that full re-render was the "重い" jank).
  const buildNativeClips = useCallback(
    (seq: EditSequence | null, cropOverride?: { id: string; crop: Record<string, number> }) => {
      const clips: Array<Record<string, unknown>> = [];
      for (const tr of seq?.tracks || []) {
        for (const c of tr.clips || []) {
          let lane: 'video' | 'overlay' | 'audio' | 'caption' | null = null;
          if (c.track === 'overlay' || c.composition === 'pip' || c.composition === 'overlay') lane = 'overlay';
          else if (c.track === 'audio') lane = 'audio';
          else if (c.track === 'video') lane = 'video';
          else if (c.track === 'caption') lane = 'caption';
          if (!lane) continue;
          if (lane === 'caption') {
            const text = (c as unknown as { text?: string }).text;
            if (text) {
              clips.push({ lane, id: String(c.id), timeline_start: c.timeline_start, timeline_end: c.timeline_end, text });
            }
            continue;
          }
          if (!c.asset_id) continue;
          const crop = cropOverride && cropOverride.id === String(c.id) ? cropOverride.crop : c.crop;
          // Pop-out = an ordinary alpha overlay clip. Once generated, it renders from its baked
          // color+alpha `{key}.pv.mp4` (HW-decodable — the old ProRes .mov was CPU-only and made
          // the timeline heavy) via `src`, transformed (move/scale/crop/trim/split) through the
          // SAME path as any clip. The bake covers a padded window, so the native inpoint is the
          // clip's source_start RELATIVE to bake_start. While it's still baking (no overlay_key
          // yet) we skip it so nothing wrong flashes; the inspector shows the progress bar.
          const popoutEff = (c.effects || []).find((e) => e.type === 'popout');
          const popoutKey = popoutEff?.params?.overlay_key as string | undefined;
          if (popoutEff && !popoutKey) continue;
          const popoutBakeStart = popoutEff?.params?.bake_start as number | undefined;
          const popoutV4 = typeof popoutBakeStart === 'number';
          const popoutSrc = popoutKey
            ? `popout-cache/${popoutKey}${popoutV4 ? '.pv.mp4' : '.mov'}`
            : undefined;
          const nativeEffects = (c.effects || [])
            .filter((e) => e.type !== 'popout')
            .map((e) => ({ type: e.type, params: e.params || {} }));
          // A fullscreen clip's サイズ・位置 sliders write `transform` (scale/pan, NOT `position`).
          // The native engine only understands position boxes, and the mapping is exact: the web
          // preview draws cover into the frame, scales about the CENTER and pans in canvas
          // fractions (drawSource) — identical to a position box of {(1-s)/2+tx, (1-s)/2+ty, s, s}
          // (box aspect = canvas aspect, so the native cover crop matches too).
          const tf = c.transform as { scale?: number; x?: number; y?: number } | null | undefined;
          const tfS = Number(tf?.scale ?? 1);
          const tfX = Number(tf?.x ?? 0);
          const tfY = Number(tf?.y ?? 0);
          const hasTf = Math.abs(tfS - 1) > 1e-4 || Math.abs(tfX) > 1e-4 || Math.abs(tfY) > 1e-4;
          const posOut = c.position
            ? { x: c.position.x, y: c.position.y, width: c.position.width, height: c.position.height }
            : hasTf
              ? { x: (1 - tfS) / 2 + tfX, y: (1 - tfS) / 2 + tfY, width: tfS, height: tfS }
              : null;
          clips.push({
            lane,
            id: String(c.id),
            asset_id: String(c.asset_id),
            source_start: popoutSrc && popoutV4
              ? Math.max(0, (c.source_start ?? 0) - (popoutBakeStart as number))
              : c.source_start ?? 0,
            timeline_start: c.timeline_start,
            timeline_end: c.timeline_end,
            ...(posOut ? { position: posOut } : {}),
            ...(crop
              ? { crop: { top: crop.top, bottom: crop.bottom, left: crop.left, right: crop.right } }
              : {}),
            ...(popoutSrc ? { src: popoutSrc } : {}),
            ...(nativeEffects.length ? { effects: nativeEffects } : {}),
          });
        }
      }
      return clips;
    },
    []
  );
  // don't thrash the rebuild; also runs on first load so the engine matches the editor's data.
  useEffect(() => {
    if (!nativeShell) return;
    const seq = editSequence;
    const t = window.setTimeout(() => {
      nativeSend({ cmd: 'rebuild', clips: buildNativeClips(seq) });
    }, 300);
    return () => window.clearTimeout(t);
  }, [editSequence, nativeShell, nativeSend, buildNativeClips]);
  // Live crop preview during a slider drag: throttled, straight to the native engine (in-place
  // update), bypassing editSequence so the heavy editor doesn't re-render on every tick.
  const [dragCrop, setDragCrop] = useState<{ top: number; bottom: number; left: number; right: number } | null>(null);
  const cropSendRef = useRef(0);
  const sendLiveCrop = useCallback(
    (clipId: string, crop: { top: number; bottom: number; left: number; right: number }) => {
      if (!nativeShell) return;
      const now = performance.now();
      if (now - cropSendRef.current < 40) return; // ~25Hz is plenty for a smooth preview
      cropSendRef.current = now;
      nativeSend({ cmd: 'rebuild', clips: buildNativeClips(editSequence, { id: clipId, crop }) });
    },
    [nativeShell, editSequence, buildNativeClips, nativeSend]
  );
  const [pendingAnnotation, setPendingAnnotation] = useState<DraftAnnotation | null>(null);
  // A freshly-drawn shape waiting for the user to pick its type (ぼかし/生成/ダンに指示) from a
  // popover anchored at the shape. Nothing is committed until a type is chosen.
  const [typePicker, setTypePicker] = useState<{ kind: 'rect' | 'freehand'; data: Record<string, unknown>; cx: number; cy: number } | null>(null);
  const [selectedId, setSelectedId] = useState<string | null>(null);
  const [selectedIds, setSelectedIds] = useState<string[]>([]);
  const [selectedSequenceClipId, setSelectedSequenceClipId] = useState<string | null>(null);
  const [selectedSequenceClipIds, setSelectedSequenceClipIds] = useState<string[]>([]);
  // Drop any in-progress crop-drag state when the selection changes so its sliders never show a
  // previous clip's uncommitted crop.
  useEffect(() => { setDragCrop(null); }, [selectedSequenceClipId]);
  const [draftRect, setDraftRect] = useState<{ start: Point; end: Point } | null>(null);
  const [draftPath, setDraftPath] = useState<Point[] | null>(null);
  const [isPointerDown, setIsPointerDown] = useState(false);
  const [isSaving, setIsSaving] = useState(false);
  const [timelineDrag, setTimelineDrag] = useState<TimelineDrag | null>(null);
  const [pendingTimelineDrag, setPendingTimelineDrag] = useState<PendingTimelineDrag | null>(null);
  const [sequenceClipDrag, setSequenceClipDrag] = useState<SequenceClipDrag | null>(null);
  // Snapshot of the sequence at the moment a clip drag starts, so overwrite/trim of
  // neighbours is computed from the ORIGINAL state each move (non-cumulative).
  const dragSnapshotRef = useRef<EditSequence | null>(null);
  // The set of clip ids that move together for the current drag (>1 = block move of the
  // whole selection; 1 = ordinary single-clip move). Captured at drag start.
  const dragSelectionRef = useRef<string[]>([]);
  // The lane (layer) a single-clip vertical drag is currently committed to. Hysteresis: only
  // changes when the cursor is clearly inside another lane, so it doesn't flicker at borders.
  const dragLayerRef = useRef<number | null>(null);
  // Lane geometry FROZEN at drag start. Hit-testing a vertical drag against the live geometry
  // is unstable: moving the clip to another layer resizes lanes (a lane with a clip is taller),
  // which shifts borders under the cursor and makes the lane flip back and forth. Freezing the
  // geometry for the duration of the drag gives a fixed, predictable target for each Y.
  const dragLaneGeomRef = useRef<Array<{ zone: 'visual' | 'audio'; layer: number; top: number; bottom: number }> | null>(null);
  // A/V link: when on, dragging/trimming a clip also moves its linked partner (same link_id).
  const [linkAV, setLinkAV] = useState(true);
  // Magnet: snap dragged clip edges to nearby clip edges / the playhead / ends. ON = stable,
  // gap-free editing; OFF = fully free movement (hold for fine adjustments).
  const [snapEnabled, setSnapEnabled] = useState(true);
  // 詰める（リップル）: メインの段のクリップを縮める・伸ばす・消す・並べ替えると、後ろの全部の段を一緒に詰める・
  // ずらす（ripple-edit.ts）。OFF は前と同じ上書き（隙間が残る）。引きずる間に Ctrl/⌘ を押すとその回だけ上書き。
  const [rippleOn, setRippleOn] = useState(() => {
    try { return typeof window === 'undefined' || window.localStorage.getItem('dan-editor-ripple') !== '0'; } catch { return true; }
  });
  useEffect(() => { try { window.localStorage.setItem('dan-editor-ripple', rippleOn ? '1' : '0'); } catch { /* ignore */ } }, [rippleOn]);
  // 詰めて動かしている間: 動かすメインのクリップ（先頭）と相方、引きずり始めのモザイクなどの一覧
  const rippleDragRef = useRef<{ ids: string[]; groups: string[][]; anns: ReviewAnnotation[] } | null>(null);
  // 並べ替えで差し込む所（メインの段に黄色い線）
  const [rippleMarker, setRippleMarker] = useState<number | null>(null);
  const [gapMenu, setGapMenu] = useState<{ x: number; y: number; gap: [number, number] } | null>(null);
  const [extraLanes, setExtraLanes] = useState<{ visual: number; audio: number }>({ visual: 0, audio: 0 });
  // タイムラインの道具（Premiere・DaVinci と同じ）: 選択 V／切る C／ロール N／スリップ Y／スライド U（2026-11-25 本人）
  const [timelineTool, setTimelineTool] = useState<'select' | 'razor' | 'roll' | 'slip' | 'slide'>('select');
  const timelineToolRef = useRef(timelineTool);
  timelineToolRef.current = timelineTool;
  // 段の高さ（1・1.5・2倍）。次に開いた時も残す
  const [laneScale, setLaneScale] = useState(() => {
    try { const v = Number(window.localStorage.getItem('dan-editor-lane-scale')); return v === 1.5 || v === 2 ? v : 1; } catch { return 1; }
  });
  useEffect(() => { try { window.localStorage.setItem('dan-editor-lane-scale', String(laneScale)); } catch { /* ignore */ } }, [laneScale]);
  // 引きずっている間は段の並びを止める（動かすたびに空の段が増えて、つかんでいる段の位置がずれないように）
  const [laneFreeze, setLaneFreeze] = useState<{ visual: number[]; audio: number[] } | null>(null);
  // 引きずる間に Ctrl/⌘ を押している＝その回だけ上書き（重なった相手を切り詰める・消す）。離していれば重ならない段へ逃がす
  const overwriteRef = useRef(false);
  // ロール・スリップ・スライドで引きずっている間の元の形
  const toolDragRef = useRef<{ tool: 'graphic'; snap: EditSequence; edge: GraphicEdge } | { tool: 'roll' | 'slip' | 'slide'; snap: EditSequence; ids: string[]; prevIds: string[]; nextIds: string[]; room: { minStart: number; maxEnd: number } } | null>(null);
  // 写しを置く処理（後ろで作る。前で使う所のために ref で持つ）
  const placeClipCopiesRef = useRef<((src: NonNullable<ClipClipboard>, shift: number, mode: 'free' | 'insert' | 'overwrite' | 'none') => unknown) | null>(null);
  // Alt で写しを引きずってメインに割り込む間の元の形
  const altInsertRef = useRef<{ src: NonNullable<ClipClipboard>; before: EditSequence | null; anns: ReviewAnnotation[]; moved: boolean; lastIds: string[] } | null>(null);
  const [openNoteKey, setOpenNoteKey] = useState<string | null>(null);
  // 送った指示（ピン・ペン・枠・素材の枠）の進み具合と、置いた直後に言葉の欄へ入る印（sendInstruction の所に説明）
  const [instrJobs, setInstrJobs] = useState<Record<string, InstrJob>>({});
  const [sendingId, setSendingId] = useState<string | null>(null);
  const [focusNoteId, setFocusNoteId] = useState<string | null>(null);
  const instrJobsRef = useRef(instrJobs);
  useEffect(() => { instrJobsRef.current = instrJobs; }, [instrJobs]);
  const laneGeomRef = useRef<Array<{ zone: 'visual' | 'audio'; layer: number; top: number; bottom: number }>>([]);
  const [isTimelineScrubbing, setIsTimelineScrubbing] = useState(false);
  const inCall = typeof window !== 'undefined' && window !== window.parent &&
    new URLSearchParams(window.location.search).get('call') === '1';
  const [timelineZoom, setTimelineZoom] = useState(() =>
    inCall ? clamp((initialSequence?.duration || 0) * 1.08 / 30, 1, 12000) : 1);
  // タイムラインの高さ（プレビューとの境目を引きずって変える）。次に開いた時も残す
  const [timelineHeight, setTimelineHeight] = useState(300);
  const timelineHeightLoaded = useRef(false);
  useEffect(() => {
    if (!timelineHeightLoaded.current) {
      timelineHeightLoaded.current = true;
      const v = Number(window.localStorage.getItem('dan-editor-timeline-height'));
      if (Number.isFinite(v) && v >= 180 && v !== timelineHeight) { setTimelineHeight(Math.min(v, 900)); return; }
    }
    try { window.localStorage.setItem('dan-editor-timeline-height', String(Math.round(timelineHeight))); } catch { /* ignore */ }
  }, [timelineHeight]);
  const [timelineResizeStart, setTimelineResizeStart] = useState<{ clientY: number; height: number } | null>(null);
  // The preview canvas (TimelinePreview) fills the aspect-locked stage exactly, so
  // the annotation overlay always maps to the full stage rect — no per-frame measuring.
  const videoContentStyle: CSSProperties = { inset: 0 };
  const [playing, setPlaying] = useState(false);
  // 再生の速さ（2026-11-15 本人「L を押したら、音のピッチを変えずに倍速再生」）。L で 2倍→3倍→4倍、
  // Space・再生ボタン・止めると等倍に戻る。音の高さはプレビューが保つ。
  // スマホの形では映像の上の速さのボタンで選び（最大10倍。2026-11-19 本人）、止めても再生し直しても選んだ速さのまま。
  const [playRate, setPlayRate] = useState(1);
  const playingNowRef = useRef(false);
  playingNowRef.current = playing;
  useEffect(() => { if (!playing && !compact) setPlayRate(1); }, [playing, compact]);
  // Editing and frame stepping use the project's output clock, including older 30 fps projects.
  const fps = Number(editSequence?.frame_rate) > 1 ? Number(editSequence?.frame_rate) : 30;

  // 親は読み直すたび（ジョブの確かめで2秒ごとなど）に新しい配列を渡してくる。中身が同じなら前の対応表を使い続け、
  // タイムラインの全部のクリップを描き直さない。
  const sequenceAssetsStableRef = useRef<{ sig: string; list: typeof sequenceAssets }>({ sig: '', list: sequenceAssets });
  const sequenceAssetsSig = JSON.stringify(sequenceAssets || []);
  if (sequenceAssetsStableRef.current.sig !== sequenceAssetsSig) sequenceAssetsStableRef.current = { sig: sequenceAssetsSig, list: sequenceAssets };
  const stableSequenceAssets = sequenceAssetsStableRef.current.list;
  const sequenceAssetMap = useMemo(
    () => new Map((stableSequenceAssets || []).map((asset) => [asset.id, asset])),
    [stableSequenceAssets]
  );

  const sequenceVideoClips = useMemo(
    () => (editSequence?.tracks || []).flatMap((track) => (track.type === 'video' ? track.clips || [] : [])),
    [editSequence]
  );
  const allSequenceClips = useMemo(
    () => (editSequence?.tracks || []).flatMap((track) => track.clips || []),
    [editSequence]
  );
  const clipLanes = useMemo(() => computeClipLanes(editSequence?.tracks || []), [editSequence]);
  // メインの段（映像のクリップがある一番下の映像の段）。詰める（リップル）はこの段のクリップに効く。
  const mainLayer = useMemo(() => mainLayerOf(editSequence?.tracks || [], clipLanes), [editSequence, clipLanes]);
  // Replay frames are a timeline decoration. The preview, edit commands, undo and saves
  // always read the actual working sequence, even while the hand is moving.
  const [replayFrame, setReplayFrame] = useState<{
    sequence: EditSequence; start: EditSequence; final: EditSequence;
  } | null>(null);
  const shownSequence = replayFrame && (editSequence === replayFrame.start || seqSig(editSequence) === seqSig(replayFrame.final))
    ? replayFrame.sequence : editSequence;
  const shownLanes = useMemo(() => shownSequence === editSequence ? clipLanes
    : computeClipLanes(shownSequence?.tracks || []), [shownSequence, editSequence, clipLanes]);
  const previewSequence = useMemo(() => dropSwitchedOff(editSequence), [editSequence]);
  const laneSwitches = editSequence?.lane_switches;
  const toggleLaneSwitch = useCallback((key: string) => {
    const field = key.startsWith('visual-') ? 'hidden' : 'muted';
    setEditSequence((current) => {
      if (!current) return current;
      const sw: LaneSwitches = { ...(current.lane_switches || {}) };
      const now = { ...(sw[key] || {}) };
      if (now[field]) delete now[field];
      else now[field] = true;
      if (Object.keys(now).length) sw[key] = now;
      else delete sw[key];
      const next: EditSequence = { ...current, lane_switches: sw };
      if (!Object.keys(sw).length) delete next.lane_switches;
      return next;
    });
  }, []);

  // 段の鍵（2026-11-25）: 鍵を掛けた段のクリップは選べない・動かせない・消せない。詰める時は一緒にずれる（ずれない）。
  const lockedLanes = useMemo(() => new Set(Object.entries(laneSwitches || {}).filter(([, v]) => v?.locked).map(([k]) => k)), [laneSwitches]);
  const isLockedClip = useCallback((id: string) => {
    if (!lockedLanes.size) return false;
    const l = clipLanes.get(String(id));
    return !!l && lockedLanes.has(`${l.zone}-${l.layer}`);
  }, [clipLanes, lockedLanes]);
  const isLockedClipRef = useRef(isLockedClip);
  isLockedClipRef.current = isLockedClip;
  const toggleLaneLock = useCallback((key: string) => {
    setEditSequence((current) => {
      if (!current) return current;
      const sw: LaneSwitches = { ...(current.lane_switches || {}) };
      const now = { ...(sw[key] || {}) };
      if (now.locked) delete now.locked;
      else now.locked = true;
      if (Object.keys(now).length) sw[key] = now;
      else delete sw[key];
      const next: EditSequence = { ...current, lane_switches: sw };
      if (!Object.keys(sw).length) delete next.lane_switches;
      return next;
    });
  }, []);
  // 段に並んでいるクリップ以外の物（モザイク・指示の箱）。クリップを置く時に重ねない
  const annPlacements = useMemo<Placement[]>(() => annotations.filter((a) => a.kind !== 'clip').map((a) => {
    const layer = Number((a.data as { layer?: number } | undefined)?.layer);
    return { id: a.id, zone: trackForIntent(a.intent), layer: Number.isFinite(layer) ? layer : 5, start: a.start, end: a.end ?? a.start + 0.2 };
  }), [annotations]);
  const annPlacementsRef = useRef(annPlacements);
  annPlacementsRef.current = annPlacements;
  const lockedLanesRef = useRef(lockedLanes);
  lockedLanesRef.current = lockedLanes;

  // NLE-style ordered lanes derived from the sequence tracks + annotations.
  // Order top→bottom: visual instructions, captions, effects, overlay video
  // layers, base video (middle), audio lanes by role, audio instructions.
  const timelineLanes = useMemo<TimelineLane[]>(() => {
    const tracks = shownSequence?.tracks || [];
    // NLE-style free layers: the only fixed rule is visual-on-top / audio-on-bottom.
    // Within each zone, layers are free — any clip/annotation can sit on any layer,
    // higher layer = closer to front (z-order). Roles/types are per-item badges, not
    // dedicated lanes.
    type Agg = { zone: 'visual' | 'audio'; layer: number; item: LaneItem };
    const aggs: Agg[] = [];

    let counter = 0;
    for (const track of tracks) {
      for (const clip of track.clips || []) {
        const lane = shownLanes.get(String(clip.id)) || { zone: track.type === 'audio' ? 'audio' : 'visual', layer: 0 };
        let itemType = 'video';
        if (track.type === 'audio') itemType = 'audio';
        else if (track.type === 'caption' || clip.track === 'caption') itemType = 'caption';
        else if (track.type === 'effect' || isRegionEffect(clip)) itemType = 'effect';
        aggs.push({
          zone: lane.zone,
          layer: lane.layer,
          item: {
            key: clip.id || `${track.id || 'tk'}-${counter++}`,
            kind: 'clip',
            itemType,
            start: clip.timeline_start,
            end: clip.timeline_end,
            clip,
          },
        });
      }
    }

    for (const a of annotations) {
      // クリップへのコメントは段に置かない（コメントしたクリップの右上の印と、選んだ時の欄に出す）
      if (a.kind === 'clip') continue;
      const zone = trackForIntent(a.intent);
      // Annotations carry their own lane via data.layer (default 5 = a lane above the clips), so
      // they can be dragged up/down between lanes like clips. Falls back to 5 for legacy ones.
      const annLayer = Number((a.data as { layer?: number } | undefined)?.layer);
      aggs.push({
        zone,
        layer: Number.isFinite(annLayer) ? annLayer : 5,
        item: { key: a.id, kind: 'annotation', itemType: a.intent, start: a.start, end: a.end ?? a.start + 0.2, annotation: a },
      });
    }

    const buildZone = (zone: 'visual' | 'audio'): TimelineLane[] => {
      const zoneAggs = aggs.filter((g) => g.zone === zone);
      const layers = new Set(zoneAggs.map((g) => g.layer));
      // ALWAYS keep one spare empty lane (plus any added via "+段") so a clip can always be
      // dragged up/down to a new lane — moving it there effectively creates the lane, and a
      // fresh spare appears. This is why video/audio clips couldn't move before: with only one
      // used lane there was no target.
      const maxUsed = layers.size ? Math.max(...layers) : 0;
      if (laneFreeze) for (const l of laneFreeze[zone]) layers.add(l);
      else for (let k = 1; k <= extraLanes[zone] + 1; k += 1) layers.add(maxUsed + k);
      if (layers.size === 0) layers.add(0);
      const ordered = Array.from(layers).sort((x, y) => (zone === 'visual' ? y - x : x - y));
      return ordered.map((layer, i) => {
        const items = zoneAggs.filter((g) => g.layer === layer).map((g) => g.item);
        const hasVideo = items.some((it) => it.itemType === 'video');
        return {
          key: `${zone}-${layer}`,
          label: `${zone === 'visual' ? '映像' : '音声'}${i + 1}`,
          zone,
          layer,
          // 音は波形が見える高さに、映像は絵が見える高さに（2026-11-13 本人「波形を出すなら縦幅を大きく」）
          height: Math.round((zone === 'audio' ? 44 : hasVideo ? 44 : 28) * laneScale),
          items,
        };
      });
    };

    return [...buildZone('visual'), ...buildZone('audio')];
  }, [shownSequence, shownLanes, annotations, extraLanes, laneFreeze, laneScale]);

  // Y-geometry of each lane within the tracks column, for vertical drag hit-testing.
  const laneGeom = useMemo(() => {
    const out: Array<{ zone: 'visual' | 'audio'; layer: number; top: number; bottom: number }> = [];
    let cursor = 0;
    timelineLanes.forEach((lane, i) => {
      if (i > 0) cursor += timelineLanes[i - 1].zone !== lane.zone ? 14 : 4;
      const top = cursor;
      cursor += lane.height;
      out.push({ zone: lane.zone, layer: lane.layer, top, bottom: cursor });
    });
    return out;
  }, [timelineLanes]);
  laneGeomRef.current = laneGeom;

  const sessionQuery = useMemo(() => {
    const params = new URLSearchParams();
    if (videoPath) params.set('video_path', videoPath);
    if (videoUrl) params.set('video_url', videoUrl);
    return params.toString();
  }, [videoPath, videoUrl]);

  const selected = annotations.find((a) => a.id === selectedId) || null;
  // Clips usually carry no `track` field (their lane's type is on the track). The side panel keys
  // its controls (size/position, crop, volume, pop-out) off clip.track, so without this a clip of
  // such a work showed only its times — no volume, no size. Fill it from the lane it sits in.
  const selectedSequenceClip = useMemo(() => {
    if (!selectedSequenceClipId) return null;
    for (const track of editSequence?.tracks || []) {
      const c = (track.clips || []).find((clip) => clip.id === selectedSequenceClipId);
      if (c) return c.track ? c : { ...c, track: track.type };
    }
    return null;
  }, [editSequence, selectedSequenceClipId]);
  const [wordSelection, setWordSelection] = useState<(WordRange & { id: string }) | null>(null);
  const [inlineCaption, setInlineCaption] = useState<{ id: string; point: { x: number; y: number } } | null>(null);
  const activeWords = wordSelection?.id === selectedSequenceClip?.id && wordSelection && wordSelection.e > wordSelection.s ? wordSelection : null;
  useEffect(() => {
    setWordSelection(null);
    setInlineCaption(null);
  }, [currentTime, playing]);

  // 選んだクリップを最後に動かした人（みきさんの手／どのダンの作業）・いつ・何を（2026-11-15 本人
  // 「誰が動かしたかどうか分からないなら分かるようにしないと」）。保存は少し遅れて届くので、変わるたびに少し待って読み直す。
  const [clipAuthor, setClipAuthor] = useState<{ id: string; label: string; t: number; what: string[]; kind: string } | null>(null);
  useEffect(() => {
    if (!roomId || !contentId || !selectedSequenceClipId) { setClipAuthor(null); return; }
    let stopped = false;
    const id = selectedSequenceClipId;
    const load = async () => {
      try {
        const res = await fetch(
          `/api/v1/production-assets/contents/${encodeURIComponent(contentId)}/clip-authors?room_id=${encodeURIComponent(roomId)}&clip_ids=${encodeURIComponent(id)}`,
          { credentials: 'include' },
        );
        if (!res.ok || stopped) return;
        const data = (await res.json()) as { clips?: Record<string, { label?: string; t?: number; what?: string[]; kind?: string }> };
        const e = data.clips?.[id];
        setClipAuthor(e ? { id, label: String(e.label || ''), t: Number(e.t || 0), what: e.what || [], kind: String(e.kind || '') } : { id, label: '', t: 0, what: [], kind: '' });
      } catch {
        // 表示だけ。読めなければ出さない
      }
    };
    const first = window.setTimeout(load, 150);
    const again = window.setTimeout(load, 2500);
    return () => { stopped = true; window.clearTimeout(first); window.clearTimeout(again); };
  }, [roomId, contentId, selectedSequenceClipId, editSequence]);
  // Clips that should appear selected: the explicitly selected ones, PLUS their A/V-linked
  // partners (so clicking audio also highlights its video and vice versa) when link is on.
  const highlightedClipIds = useMemo(() => {
    const ids = new Set(selectedSequenceClipIds);
    if (linkAV) {
      const linkIds = new Set(
        allSequenceClips.filter((c) => ids.has(c.id) && c.link_id).map((c) => c.link_id)
      );
      allSequenceClips.forEach((c) => {
        if (c.link_id && linkIds.has(c.link_id)) ids.add(c.id);
      });
    }
    return ids;
  }, [allSequenceClips, linkAV, selectedSequenceClipIds]);
  const danReplayingRef = useRef(false);
  const savedSequence = useRef(initialSequence || null);
  const pendingSave = useRef<Promise<void> | null>(null);
  const acknowledged = useRef<{ submitted: EditSequence | null } | null>(null);
  const [saveEpoch, setSaveEpoch] = useState(0);
  const gestureActive = !!(sequenceClipDrag || timelineDrag || pendingTimelineDrag || dragCrop || isPointerDown);
  const lastSyncedAnnSig = useRef(seqSig(initialAnnotations || []));
  const localAnnSigs = useRef<Set<string>>(new Set([seqSig(initialAnnotations || [])]));
  const rememberLocalSig = (set: React.MutableRefObject<Set<string>>, sig: string) => {
    const s = set.current;
    s.add(sig);
    if (s.size > 80) s.delete(s.values().next().value as string);
  };
  useEffect(() => { rememberLocalSig(localAnnSigs, seqSig(annotations)); }, [annotations]);
  // A drag computes from its pointer-down snapshot. Receive changes after pointer-up.
  // A PATCH response belongs to the snapshot sent; any later keystrokes stay on top.
  useLayoutEffect(() => {
    if (gestureActive || pendingSave.current) return;
    const remote = initialSequence || null;
    const ack = acknowledged.current;
    if (!ack && remote === savedSequence.current) return;
    const from = ack ? ack.submitted : savedSequence.current;
    acknowledged.current = null;
    savedSequence.current = remote;
    if (seqSig(remote) === seqSig(from)) return; // A plain acknowledgement has no remote changes to apply.
    const next = seqSig(from) === seqSig(editSequence) ? remote : rebaseSequence(remote, from, editSequence);
    if (seqSig(next) === seqSig(editSequence)) return;
    closeOwnBurst();
    histPrevRef.current = { annotations, sequence: next };
    setEditSequence(next);
  }, [initialSequence, gestureActive, saveEpoch, annotations, editSequence]);

  // ---- Dan's hands: every step Dan publishes on this content is replayed here as motion ----
  // The edit itself is already saved on the server the instant Dan makes it; only the SHOWING is
  // slowed to a pace the eye can follow: Dan's hand points at the clip, which glows and
  // slides / stretches / appears / disappears. The replay always ends on the saved sequence.
  // The playhead and the owner's own selection are the owner's: the replay never moves them
  // (11/10 owner: "自分のUIを奪われてしまうのは避けたい"). Dan checks frames server-side.
  const editSequenceRef = useRef(editSequence);
  const danPlayingRef = useRef(false);
  const onExternalEditRef = useRef(onExternalEdit);
  useEffect(() => {
    editSequenceRef.current = editSequence;
    danPlayingRef.current = playing;
    onExternalEditRef.current = onExternalEdit;
  });
  const [danReplay, setDanReplay] = useState(false);
  const [danTouch, setDanTouch] = useState<{ ids: string[]; appear: string[]; vanish: string[] }>({ ids: [], appear: [], vanish: [] });
  // Where Dan's hand is, in screen coordinates. `edge` set = the clip Dan touches is outside the
  // owner's view: no hand, a soft glow on that side of the timeline instead (11/10 owner: "画面外で
  // 編集を行っているなら、その方向にぼんやりとした光をセンサーのように出せ").
  const [danCursor, setDanCursor] = useState<{ x: number; y: number; edge: 'left' | 'right' | 'top' | 'bottom' | null } | null>(null);
  const danTargetRef = useRef<string[]>([]);
  const feedAfterRef = useRef(-1);
  const feedQueueRef = useRef<Array<{ entries: DanFeedEntry[]; sequence: EditSequence | null; stale?: boolean }>>([]);
  const feedRunningRef = useRef(false);

  const replayGeneration = useRef(0);
  useEffect(() => {
    const interrupt = () => {
      replayGeneration.current++;
      feedQueueRef.current = [];
      setReplayFrame(null);
    };
    window.addEventListener('pointerdown', interrupt, true);
    window.addEventListener('keydown', interrupt, true);
    return () => {
      interrupt();
      window.removeEventListener('pointerdown', interrupt, true);
      window.removeEventListener('keydown', interrupt, true);
    };
  }, []);

  /** Where the hand goes for the clips Dan touches: on the clip when the owner can see it, else
   *  a glow on the timeline's edge toward it. Never scrolls or zooms the owner's view. */
  const placeDanHand = useCallback(() => {
    const root = timelineScrollRef.current;
    const ids = danTargetRef.current;
    if (!root || !ids.length) return;
    const el = ids
      .map((id) => (root.querySelector(`[data-clip-id="${CSS.escape(id)}"]`)
        || root.querySelector(`[data-clip-ids~="${CSS.escape(id)}"]`)) as HTMLElement | null)
      .find(Boolean);
    if (!el) return;
    const r = el.getBoundingClientRect();
    const box = root.getBoundingClientRect();
    // The visible part of the lanes: the panel can reach past the bottom of the window.
    const visTop = Math.max(box.top, 0);
    const visBottom = Math.min(box.bottom, window.innerHeight);
    const cx = r.left + r.width / 2;
    const cy = r.top + r.height / 2;
    let edge: 'left' | 'right' | 'top' | 'bottom' | null = null;
    if (r.right < box.left + 8) edge = 'left';
    else if (r.left > box.right - 8) edge = 'right';
    else if (r.bottom < visTop + 4) edge = 'top';
    else if (r.top > visBottom - 4) edge = 'bottom';
    let x: number;
    let y: number;
    if (edge === 'left' || edge === 'right') {
      x = edge === 'left' ? box.left : box.right;
      y = clamp(cy, visTop + 40, visBottom - 40);
    } else if (edge) {
      x = clamp(cx, box.left + 60, box.right - 60);
      y = edge === 'top' ? visTop : visBottom;
    } else {
      // Keep the hand inside the visible timeline even when the bar is partly off-screen.
      x = clamp(r.left + Math.min(r.width / 2, 24), Math.max(r.left, box.left) + 4, box.right - 24);
      y = clamp(cy, visTop + 8, visBottom - 16);
    }
    x = Math.round(x);
    y = Math.round(y);
    setDanCursor((cur) => (cur && cur.x === x && cur.y === y && cur.edge === edge ? cur : { x, y, edge }));
  }, []);

  /** Point the hand at these clips; resolves once it points (the owner's view stays put). */
  const pointDanAt = useCallback((ids: string[]) => new Promise<void>((done) => {
    danTargetRef.current = ids;
    // Two frames: React commits the step, then the bar has its new box.
    // 隠れたタブでは requestAnimationFrame が止まり、ここで待ち続けた手の再生が、タブを開いた時に
    // まとめて流れていた（2026-11-14 本人「1時間後に開くとダンの手が動き出す」）。止まらないよう時間でも抜ける。
    let finished = false;
    const finish = () => { if (finished) return; finished = true; placeDanHand(); done(); };
    window.requestAnimationFrame(() => window.requestAnimationFrame(finish));
    window.setTimeout(finish, 120);
  }), [placeDanHand]);

  // While Dan works, follow the owner's own scrolling/zooming and the bars' slide animation: the
  // hand stays on the clip, and turns into the edge glow (or back) as the clip leaves/enters view.
  useEffect(() => {
    if (!danReplay) return;
    let raf = 0;
    const loop = () => {
      placeDanHand();
      raf = window.requestAnimationFrame(loop);
    };
    raf = window.requestAnimationFrame(loop);
    return () => window.cancelAnimationFrame(raf);
  }, [danReplay, placeDanHand]);

  const runDanFeed = useCallback(async () => {
    if (feedRunningRef.current) return;
    feedRunningRef.current = true;
    const wait = (ms: number) => new Promise((r) => window.setTimeout(r, ms));
    try {
      while (feedQueueRef.current.length) {
        // 手の動きは、ダンが今している直しだけを見せる。見ていない間（タブが隠れている）に届いた直しや、
        // 届いてから時間がたった直しは、動きで再生せずに今の形へすぐ合わせる（後から再生しない）。
        const pending = feedQueueRef.current;
        if (document.hidden || pending.some((b) => b.stale)) {
          feedQueueRef.current = [];
          continue;
        }
        const batch = feedQueueRef.current.shift()!;
        const finalSeq = batch.sequence;
        const start = editSequenceRef.current;
        // A manual edit not yet saved: never paint over it; the normal sync decides.
        if (!finalSeq || !start || seqSig(start) !== seqSig(savedSequence.current) || pendingSave.current) continue;
        danReplayingRef.current = true;
        setDanReplay(true);
        const generation = replayGeneration.current;
        const steps = buildDanSteps(batch.entries, start);
        const stepMs = steps.length > 14 ? Math.max(260, Math.round(9000 / steps.length)) : 700;
        const shown = clipStateMap(start);
        for (const step of steps) {
          // 途中でタブが隠れたら、残りは動かさずに最後の形へ
          if (document.hidden || generation !== replayGeneration.current) break;
          const vanish = step.filter((c) => c.removed).map((c) => String(c.clip_id));
          const ids = step.map((c) => String(c.clip_id));
          if (vanish.length) {
            await pointDanAt(vanish);
            setDanTouch({ ids, appear: [], vanish });
            await wait(Math.min(380, stepMs * 0.55));
          }
          const appear: string[] = [];
          for (const ch of step) {
            const id = String(ch.clip_id);
            if (ch.removed) { shown.delete(id); continue; }
            if (!shown.has(id)) appear.push(id);
            shown.set(id, { ...(shown.get(id) || {}), ...(ch.after || {}) });
          }
          if (generation !== replayGeneration.current) break;
          setReplayFrame({ sequence: assembleDanSequence(shown, start, finalSeq), start, final: finalSeq });
          const kept = ids.filter((id) => !vanish.includes(id));
          setDanTouch({ ids: kept, appear, vanish: [] });
          if (kept.length) await pointDanAt(kept);
          await wait(stepMs);
        }
        setReplayFrame(null);
        await wait(250);
        danReplayingRef.current = false;
      }
    } finally {
      danReplayingRef.current = false;
      feedRunningRef.current = false;
      setReplayFrame(null);
      setDanReplay(false);
      setDanTouch({ ids: [], appear: [], vanish: [] });
      window.setTimeout(() => { if (!feedRunningRef.current) { danTargetRef.current = []; setDanCursor(null); } }, 900);
    }
  }, [pointDanAt]);

  // プレビューの上でマウスを置いた・押した所。通話で「ここ」と言いながら指した所をダンが分かるよう、下の知らせに足す
  // （2026-11-17。読むのは通話: app/services/voice_editor.py）。同じ所なら知らせ直さない
  const [previewPoint, setPreviewPoint] = useState<{ x: number; y: number; ids: string[]; pressed: boolean; at: number } | null>(null);
  const handlePreviewPoint = useCallback((p: { x: number; y: number; ids: string[]; pressed: boolean } | null) => {
    setPreviewPoint((prev) => {
      if (!p) return prev ? { ...prev, pressed: false, at: -Math.abs(prev.at) } : prev;   // 外れた: 最後の所を「外れた」として残す
      if (prev && prev.at > 0 && !p.pressed && Math.abs(prev.x - p.x) < 0.02 && Math.abs(prev.y - p.y) < 0.02 && prev.ids.join('|') === p.ids.join('|')) return prev;
      return { ...p, at: Date.now() };
    });
  }, []);

  // 「ここ」「この字幕」をダンが分かるよう、再生位置と選んだクリップを知らせる（ネイティブ版と同じ
  // editor_state.json。読むのは「ダンと制作」と本体のチャットと通話のダン: app/services/timeline_live.py）。
  // 止まっている時は0.15秒まとめて、再生中は0.5秒ごとに必ず送る。前は再生中も「2秒変化が無ければ」送る形で、
  // 再生位置は0.125秒ごとに変わるので再生中は一度も届かず、ダンは再生前の位置を見ていた（2026-11-24）
  const editorStateSentRef = useRef(0);
  // 同じ部屋のエディターを何枚も開いた時、ダンに今の様子を知らせるのは最後にみきさんが触った窓だけ
  // （知らせる先は部屋ごとに1つの editor_state.json。裏の窓が上書きすると、ダンが見ていない方の作品を「ここ」と取る）。
  // 触った窓が localStorage の印を取り、印が移ったらすぐ知らせ直す（2026-11-25 同じ部屋で複数の窓を開けるようにした）
  const editorWindowIdRef = useRef('');
  const [editorWindowTurn, setEditorWindowTurn] = useState(0);
  useEffect(() => {
    if (!roomId) return;
    if (!editorWindowIdRef.current) editorWindowIdRef.current = Math.random().toString(36).slice(2);
    const key = `dan-editor-active-${roomId}`;
    let last = 0;
    const claim = (notify: boolean) => {
      const now = Date.now();
      if (now - last < 800) return;
      last = now;
      try {
        if (localStorage.getItem(key) === editorWindowIdRef.current) return;
        localStorage.setItem(key, editorWindowIdRef.current);
      } catch { return; }
      if (notify) setEditorWindowTurn((n) => n + 1);
    };
    claim(false);   // 開いたばかりの窓が今の窓
    const onTouch = () => claim(true);
    window.addEventListener('focus', onTouch);
    window.addEventListener('pointerdown', onTouch, true);
    window.addEventListener('pointermove', onTouch, true);
    window.addEventListener('keydown', onTouch, true);
    return () => {
      window.removeEventListener('focus', onTouch);
      window.removeEventListener('pointerdown', onTouch, true);
      window.removeEventListener('pointermove', onTouch, true);
      window.removeEventListener('keydown', onTouch, true);
    };
  }, [roomId]);
  useEffect(() => {
    if (!roomId || !contentId) return;
    const wait = playing ? Math.max(0, 500 - (performance.now() - editorStateSentRef.current)) : 150;
    const timer = window.setTimeout(() => {
      try {
        const owner = localStorage.getItem(`dan-editor-active-${roomId}`);
        if (owner && editorWindowIdRef.current && owner !== editorWindowIdRef.current) return;   // 別の窓が今の窓
      } catch { /* 印を読めなければ今までどおり知らせる */ }
      editorStateSentRef.current = performance.now();
      const ids = new Set(selectedSequenceClipIds.length ? selectedSequenceClipIds : selectedSequenceClipId ? [selectedSequenceClipId] : []);
      const selected: Array<Record<string, unknown>> = [];
      (editSequence?.tracks || []).forEach((track, lane) => {
        for (const clip of track.clips || []) {
          if (ids.has(clip.id)) selected.push({ id: clip.id, lane, timeline_start: clip.timeline_start, timeline_end: clip.timeline_end, text: clip.text || undefined });
        }
      });
      void fetch('/api/v1/production-assets/editor-state', {
        method: 'POST',
        credentials: 'include',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({
          room_id: roomId, content_id: contentId, screen: 'editor', playhead: Math.round(currentTime * 100) / 100, playing, selected,
          pointer: previewPoint ? { x: previewPoint.x, y: previewPoint.y, ids: previewPoint.ids, pressed: previewPoint.pressed,
            inside: previewPoint.at > 0, age_ms: Math.max(0, Date.now() - Math.abs(previewPoint.at)) } : null,
        }),
      }).catch(() => {});
    }, wait);
    return () => window.clearTimeout(timer);
  }, [roomId, contentId, currentTime, playing, selectedSequenceClipId, selectedSequenceClipIds, editSequence, previewPoint, editorWindowTurn]);

  // エディターの窓の中身が新しいプログラムに替わる時（lib/editor-live.ts）: 再生位置・選択・拡大・送りの位置・元に戻す手を渡す。
  // 下の takeCarry は、作品が変わった時に元に戻す手を空にする処理（上）より後に動く
  const carryRef = useRef<TimelineCarry | null>(null);
  const mountedAtRef = useRef(0);
  useEffect(() => {
    mountedAtRef.current = performance.now();
    const carried = contentId ? takeLiveState<TimelineCarry>(`video:${contentId}`) : undefined;
    if (!carried) return;
    carryRef.current = carried;
    histPastRef.current = carried.past;
    histFutureRef.current = carried.future;
    setSelectedId(carried.selectedId);
    setSelectedIds(carried.selectedIds);
    setSelectedSequenceClipId(carried.clipId);
    setSelectedSequenceClipIds(carried.clipIds);
    setTimelineZoom(carried.zoom);
    setTool(carried.tool);
    setTimelineTool(carried.timelineTool);
    setSnapEnabled(carried.snap);
    setLinkAV(carried.link);
    setExtraLanes(carried.lanes);
    setPlayRate(carried.rate);
    setCurrentTime(carried.time);
    liveTimeRef.current = carried.time;
    setSeekRev((v) => v + 1);
    engPosRef.current = { pos: carried.time, wall: performance.now() };
  }, [contentId]);
  const liveCarryRef = useRef<() => TimelineCarry>(null!);
  const liveBlockRef = useRef<() => string | null>(null!);
  const placePlayheadRef = useRef<(t: number) => void>(() => {});
  useEffect(() => { placePlayheadRef.current = placePlayhead; });
  useEffect(() => {
    liveCarryRef.current = () => {
      closeOwnBurst();
      const sc = timelineScrollRef.current;
      return {
        time: liveTimeRef.current, zoom: timelineZoomRef.current, scroll: sc ? [sc.scrollLeft, sc.scrollTop] : null,
        selectedId, selectedIds, clipId: selectedSequenceClipId, clipIds: selectedSequenceClipIds,
        tool, timelineTool, snap: snapEnabled, link: linkAV, lanes: extraLanes, rate: playRate,
        past: histPastRef.current, future: histFutureRef.current,
      };
    };
    liveBlockRef.current = () => {
      if (playing) return 'playing';
      if (gestureActive || isTimelineScrubbing || timelineResizeStart) return 'drag';
      if (pendingAnnotation || typePicker || draftRect || draftPath || clipMenu || gapMenu || sendingId) return 'open';
      if (danReplayingRef.current || feedQueueRef.current.length) return 'dan';   // ダンの手の動きを途中で切らない
      if (canSaveTimeline && (pendingSave.current || failedSave.current || seqSig(editSequence) !== seqSig(savedSequence.current)
        || seqSig(annotations) !== lastSyncedAnnSig.current)) return 'unsaved';
      return null;
    };
  });
  useEffect(() => registerLivePart(`video:${contentId}`, {
    save: () => liveCarryRef.current(),
    blocked: () => liveBlockRef.current(),
    // 作品の中身・ダンの直しの受け口・最初のコマがそろってから
    ready: () => !!editSequenceRef.current && feedAfterRef.current >= 0 && performance.now() - mountedAtRef.current > 1500,
    settle: () => {
      const c = carryRef.current;
      const sc = timelineScrollRef.current;
      if (!c) return;
      placePlayheadRef.current(liveTimeRef.current);
      if (sc && c.scroll) [sc.scrollLeft, sc.scrollTop] = c.scroll;
    },
  }), [contentId]);

  useEffect(() => {
    if (!roomId || !contentId) return;
    let stopped = false;
    let timer: number | undefined;
    feedAfterRef.current = -1;
    const tick = async () => {
      try {
        const res = await fetch(
          `/api/v1/production-assets/contents/${encodeURIComponent(contentId)}/edit-feed?room_id=${encodeURIComponent(roomId)}&after=${feedAfterRef.current}`,
          { credentials: 'include' },
        );
        if (res.ok) {
          const data = (await res.json()) as { last?: number; entries?: DanFeedEntry[]; sequence?: EditSequence | null; now?: number };
          if (stopped) return;
          const opened = feedAfterRef.current < 0;
          feedAfterRef.current = Math.max(feedAfterRef.current, Number(data.last || 0));
          if (!opened && data.entries?.length) {
            // 一番新しい1手がサーバーの時計で8秒より前なら、今の直しではない（隠れていた・つながりが切れていた）
            const newest = Math.max(...data.entries.map((e) => Number(e.t || 0)));
            const stale = document.hidden || (Number(data.now || 0) > 0 && newest > 0 && Number(data.now) - newest > 8);
            feedQueueRef.current.push({ entries: data.entries, sequence: data.sequence || null, stale });
            onExternalEditRef.current?.();
            void runDanFeed();
          }
        }
      } catch {
        // next tick retries (sandbox reload etc.)
      }
      if (!stopped) timer = window.setTimeout(tick, document.hidden ? 4000 : 800);
    };
    void tick();
    return () => { stopped = true; if (timer) window.clearTimeout(timer); };
  }, [roomId, contentId, runDanFeed]);

  const sequenceDuration = useMemo(
    () => Number(editSequence?.duration || Math.max(0, ...sequenceVideoClips.map((clip) => clip.timeline_end || 0))),
    [editSequence, sequenceVideoClips]
  );
  // Real content end (used for the time readout and playback).
  const contentDuration = sequenceDuration > 0 ? sequenceDuration : duration;
  // The timeline VIEW spans a bit past the content so there's breathing room at the end to
  // drop/move clips (otherwise the last clip is flush against the right edge = cramped).
  // Every px<->sec mapping uses this, so clips, drags and scrub all stay consistent.
  const timelineDuration = contentDuration > 0 ? contentDuration + Math.max(3, contentDuration * 0.08) : contentDuration;
  // Long timelines need a deeper zoom. 2026-11-14 本人「最大にズームしても寄りきれない」: 前は画面に約20秒が
  // 映る所で止まっていた。今は約0.5秒（30コマの動画で1コマ70px前後）まで寄れる。タイムラインの幅は
  // ブラウザが扱える長さ（約3,300万px）より十分小さい1,200万倍×画面幅までに抑える。
  const maxTimelineZoom = Math.max(8, Math.min(12000, Math.ceil((timelineDuration || 0) / 0.5)));
  const previewAspect = useMemo(() => {
    const [a, b] = (editSequence?.format || initialSequence?.format || '9:16').split(':');
    return `${Number(a) || 9} / ${Number(b) || 16}`;
  }, [editSequence?.format, initialSequence?.format]);

  // Captions in the NATIVE shell now render with the SAME web <CaptionLayer> the browser preview
  // uses, as an HTML overlay over the (transparent) preview area on top of the native video — made
  // possible by the compositing flip (webview is now ABOVE the video). This restores full caption
  // styling AND instant edit reflection (no native rebuild round-trip). Data lives in the timeline
  // JSON (single source of truth) → Dan's edits and the FFmpeg export read the very same captions.
  const [stageCssW, setStageCssW] = useState(0);
  const captionDims = useMemo(() => {
    const [a, b] = (editSequence?.format || initialSequence?.format || '9:16').split(':').map(Number);
    const ratio = a && b ? a / b : 9 / 16;
    const MAX = 900; // matches timeline-preview's canvasDims
    return ratio >= 1 ? { w: MAX, h: Math.round(MAX / ratio) } : { w: Math.round(MAX * ratio), h: MAX };
  }, [editSequence?.format, initialSequence?.format]);
  const renderCaptions = useMemo<RenderCaption[]>(() => {
    // Detect captions exactly like the GES rebuild watcher (which found all 74): by the per-clip
    // `c.track === 'caption'` field across ALL tracks — NOT by the track's `type`, which isn't
    // reliably 'caption' for these clips.
    const out: RenderCaption[] = [];
    for (const tr of editSequence?.tracks || []) {
      for (const c of tr.clips || []) {
        if (c.track !== 'caption') continue;
        const text = (c as unknown as { text?: string }).text;
        if (typeof text !== 'string') continue;
        out.push({
          id: String(c.id),
          text: String(text),
          start: Number(c.timeline_start || 0),
          end: Number(c.timeline_end || 0),
          design: (c.style || {}) as CaptionDesign,
          words: c.words || undefined,
          transform_keys: c.transform_keys,
          opacity: c.opacity,
        });
      }
    }
    return out;
  }, [editSequence]);
  // Stable callbacks: passing inline arrows would change every render and re-run the
  // preview's playback effect each frame, resetting its master clock (stutter/rewind).
  // 再生中の時刻は毎コマここに入る。赤線・時刻の表示・タイムラインの送りはこの値で直接動かし、
  // エディター全体（React の currentTime）は 8回/秒だけ更新する。毎コマ全体を描き直すと、
  // クリップの多い作品・全体表示で再生がカクついていた（2026-11-13 本人「ズームアウトすると一気にカクつく」）。
  const liveTimeRef = useRef(0);
  const playingRef = useRef(false);
  const scrubbingRef = useRef(false);
  const timelineDurationRef = useRef(0);
  const trackWidthRef = useRef(0);
  // ズームの見せるだけの値（zoom-preview.ts）と、今タイムラインを何倍に引き伸ばして見せているか
  const zoomPreview = useMemo<ZoomPreview>(() => createZoomPreview(), []);
  const zoomScaleRef = useRef(1);
  const timelineZoomRef = useRef(1);
  const timeReadoutRef = useRef<HTMLSpanElement>(null);
  const lastTimeStateRef = useRef(0);
  const timeFlushRef = useRef<number | null>(null);
  timelineDurationRef.current = timelineDuration || 0;
  playingRef.current = playing;
  const placePlayhead = useCallback((t: number) => {
    const bar = playheadBarRef.current;
    const td = timelineDurationRef.current;
    const w = trackWidthRef.current || timelineRef.current?.offsetWidth || 0;
    const x = td && w ? (t / td) * w : 0;
    const k = zoomScaleRef.current;
    // 拡大率を変えている途中はタイムラインを k 倍に引き伸ばして見せている。赤線は中で1pxのまま、目盛りの頭は k 倍の所
    if (bar) bar.style.transform = k === 1 ? `translate3d(${x}px,0,0)` : `translate3d(${x}px,0,0) scaleX(${1 / k})`;
    if (playheadHeadRef.current) playheadHeadRef.current.style.transform = `translate3d(${x * k}px,0,0)`;
  }, []);
  // 再生中の送り: 赤線が右端に来たら1画面めくる（Premiere の「ページスクロール」と同じ）。
  // 少しずつ送ると、毎コマ全部のクリップを描き直すことになる。
  const followPlayhead = useCallback((t: number) => {
    const scroller = timelineScrollRef.current;
    const track = timelineRef.current;
    const td = timelineDurationRef.current;
    const w = trackWidthRef.current;
    if (!scroller || !track || !td || !w || danReplayingRef.current) return;
    const playX = track.offsetLeft + (t / td) * w;
    const left = scroller.scrollLeft;
    const right = left + scroller.clientWidth;
    if (playX > right - 24 || playX < left) scroller.scrollLeft = Math.max(0, playX - 40);
  }, []);
  const handlePreviewTime = useCallback((t: number) => {
    liveTimeRef.current = t;
    // 読む（送りの判定）→書く（赤線・時刻）の順にして、毎コマの強制レイアウトを避ける
    if (playingRef.current && !scrubbingRef.current) followPlayhead(t);
    placePlayhead(t);
    // 表示は 0.1秒単位なので、文字が変わる時だけ書く（毎コマ書くと毎コマ組み直し・塗り直しが起きる）
    const label = fmtTime(t);
    const ro = timeReadoutRef.current;
    if (ro && ro.textContent !== label) ro.textContent = label;
    if (!playingRef.current) { setCurrentTime(t); return; }
    const now = performance.now();
    if (now - lastTimeStateRef.current >= 125) {
      lastTimeStateRef.current = now;
      setCurrentTime(t);
    } else if (timeFlushRef.current == null) {
      // 最後の値を必ず届ける（再生の終わり・止めた瞬間の位置がずれないように）
      timeFlushRef.current = window.setTimeout(() => {
        timeFlushRef.current = null;
        lastTimeStateRef.current = performance.now();
        setCurrentTime(liveTimeRef.current);
      }, 130);
    }
  }, [placePlayhead, followPlayhead]);
  const handlePreviewEnded = useCallback(() => setPlaying(false), []);
  // The playhead FOLLOWS the engine's real playback position (engPosRef = last reported position +
  // the wall-clock time it arrived). The picture stalls ~150-650ms at each clip boundary while the
  // HW decoder re-inits; a free wall-clock bar would run ahead during those stalls (the desync).
  // Following the engine keeps the bar locked to the picture — it stalls when the picture stalls.
  const engPosRef = useRef({ pos: 0, wall: 0 });
  // The thin playhead bar is moved DIRECTLY via this ref at 60Hz (no React re-render), so the heavy
  // 324-clip editor doesn't re-render every frame just to nudge the bar (that 60Hz full re-render
  // was churning ~13MB/s and leaking detached DOM → renderer OOM). React `currentTime` is updated
  // at ~12Hz only for the reactive bits (captions / annotations / time readout) which don't need 60Hz.
  const playheadBarRef = useRef<HTMLDivElement>(null);
  const playheadHeadRef = useRef<HTMLDivElement>(null);
  // Magnet for the PLAYHEAD: the clip-join times (every clip's start AND end, plus 0) that the
  // scrubbing red line snaps onto when 🧲 is ON, so it clicks precisely onto cut points.
  const playheadSnapPoints = useMemo(() => {
    const pts = new Set<number>([0]);
    for (const c of allSequenceClips) {
      pts.add(Number((c.timeline_start || 0).toFixed(3)));
      pts.add(Number((c.timeline_end || 0).toFixed(3)));
    }
    return Array.from(pts).sort((a, b) => a - b);
  }, [allSequenceClips]);
  const seekTimeline = useCallback(
    (time: number, exact = false) => {
      const maxDuration = timelineDuration || duration || 0;
      let target = clamp(time, 0, maxDuration);
      // Magnet (same 🧲 toggle as clip-drag): snap the playhead onto the nearest clip join within
      // ~8px so it "clicks" onto cut points. OFF or nothing close -> free scrub (target unchanged).
      if (!exact && snapEnabled && maxDuration > 0) {
        const width = timelineRef.current?.offsetWidth || 0;
        if (width > 0) {
          const tol = (8 / width) * timelineDuration;
          let best = target;
          let bd = tol;
          for (const g of playheadSnapPoints) {
            const d = Math.abs(target - g);
            if (d < bd) { bd = d; best = g; }
          }
          target = best;
        }
      }
      const nextTime = Number(clamp(target, 0, maxDuration).toFixed(3));
      // Preserve play state: seeking (incl. clicking the ruler) does NOT stop playback. Anchor the
      // follow-clock at the seek target so the bar jumps there and then stays put until the engine
      // confirms it actually resumed there (the engine keeps reporting the target while it re-prerolls).
      setCurrentTime(nextTime);
      liveTimeRef.current = nextTime;
      placePlayhead(nextTime);
      if (timeReadoutRef.current) timeReadoutRef.current.textContent = fmtTime(nextTime);
      setSeekRev((v) => v + 1);
      engPosRef.current = { pos: nextTime, wall: performance.now() };
      if (nativeShell) nativeSend({ cmd: 'seek', pos: nextTime });
    },
    [duration, timelineDuration, nativeShell, nativeSend, snapEnabled, playheadSnapPoints, placePlayhead]
  );
  // 確かめの道具（?previewdiag=1 の時だけ）: 再生位置を秒で動かす
  useEffect(() => {
    if (typeof window === 'undefined' || new URLSearchParams(window.location.search).get('previewdiag') !== '1') return;
    (window as unknown as { __seekTimeline?: (t: number) => void }).__seekTimeline = seekTimeline;
  }, [seekTimeline]);

  // P キーの全画面: プレビューの欄（映像と字幕・ぼかしの枠）を画面いっぱいに出す
  const previewAreaRef = useRef<HTMLDivElement | null>(null);
  const [previewFullscreen, setPreviewFullscreen] = useState(false);
  const togglePreviewFullscreen = useCallback(() => {
    const el = previewAreaRef.current;
    if (!el) return;
    if (document.fullscreenElement) void document.exitFullscreen().catch(() => {});
    else void el.requestFullscreen().catch(() => {});
  }, []);
  useEffect(() => {
    const on = () => setPreviewFullscreen(!!document.fullscreenElement && document.fullscreenElement === previewAreaRef.current);
    document.addEventListener('fullscreenchange', on);
    return () => document.removeEventListener('fullscreenchange', on);
  }, []);

  // Native transport bridge: in the desktop shell the GES engine is the playback source.
  // Drive it from the editor's transport, and take the engine's position back for the playhead.
  useEffect(() => {
    if (!nativeShell) return;
    nativeSend({ cmd: playing ? 'play' : 'pause' });
  }, [playing, nativeShell, nativeSend]);
  // (captions now render as the web <CaptionLayer> overlay above — no native caption text is sent)
  // Playhead = engine position, interpolated forward by at most ONE feedback interval so the bar
  // is smooth between the ~30Hz updates but can NEVER run ahead of the picture: during a stall the
  // engine keeps reporting the same position, so the interpolation resets every ~33ms (drift ≤ the
  // cap below). This is what makes the bar and the video/audio stay in lock-step.
  useEffect(() => {
    if (!nativeShell || !playing) return;
    engPosRef.current = { ...engPosRef.current, wall: performance.now() }; // re-anchor on play
    let raf = 0;
    let lastState = 0;
    const max = timelineDuration || duration || 0;
    const loop = (now: number) => {
      const e = engPosRef.current;
      const elapsed = Math.min(Math.max((performance.now() - e.wall) / 1000, 0), 0.08);
      const pos = max > 0 ? Math.min(e.pos + elapsed, max) : e.pos + elapsed;
      // 60Hz: move ONLY the thin bar via the ref — no React re-render of the heavy editor.
      liveTimeRef.current = pos;
      placePlayhead(pos);
      // ~12Hz: update React currentTime for the reactive bits (captions/annotations/time readout).
      if (now - lastState > 80) {
        lastState = now;
        setCurrentTime(pos);
      }
      raf = requestAnimationFrame(loop);
    };
    raf = requestAnimationFrame(loop);
    return () => cancelAnimationFrame(raf);
  }, [nativeShell, playing, timelineDuration, duration, placePlayhead]);
  useEffect(() => {
    if (!nativeShell) return;
    const wv = (window as unknown as { chrome?: { webview?: { addEventListener(t: string, h: (e: { data: unknown }) => void): void; removeEventListener(t: string, h: (e: { data: unknown }) => void): void } } }).chrome?.webview;
    if (!wv) return;
    const onMsg = (e: { data: unknown }) => {
      try {
        const d = JSON.parse(String(e.data));
        if (d && d.type === 'pos' && typeof d.t === 'number') {
          // record the engine's REAL position; the rAF loop above follows it (never runs ahead).
          engPosRef.current = { pos: d.t, wall: performance.now() };
        }
      } catch {
        /* ignore */
      }
    };
    wv.addEventListener('message', onMsg);
    return () => wv.removeEventListener('message', onMsg);
  }, [nativeShell]);
  const isActiveAnnotation = useCallback(
    (annotation: Pick<ReviewAnnotation, 'start' | 'end'>) => (
      currentTime >= annotation.start && currentTime <= (annotation.end ?? annotation.start + 0.2)
    ),
    [currentTime]
  );
  const effectiveDrawStart = useMemo(() => {
    return Number(currentTime.toFixed(2));
  }, [currentTime]);
  // Blur regions active at a GIVEN time t, resolved to their position. Drawn ON the canvas (in
  // TimelinePreview) — NOT via CSS backdrop-filter, which flickers. This is a function of t (not a
  // value at currentTime) so the playback loop can evaluate it at the SAME clock the video frame
  // uses — otherwise the box lags the frame by a React cycle and a moving target peeks out.
  const blurRegionsAt = useCallback((t: number) => {
    return annotations
      .filter((a) => a.intent === 'blur' && a.kind === 'rect' && t >= a.start && t <= (a.end ?? a.start + 0.2))
      .map((a) => {
        const d = (a.data || {}) as { x?: number; y?: number; width?: number; height?: number; track?: boolean; track_boxes?: Record<string, number[]>; keyframes?: Keyframe[] };
        // priority: manual keyframes (interpolated) > OCR track path > static box
        const kf = d.keyframes && d.keyframes.length ? keyframeBoxAt(d.keyframes, t) : null;
        const tracked = !kf && d.track ? trackedBoxAt(d.track_boxes, t) : null;
        return kf || tracked || { x: Number(d.x || 0), y: Number(d.y || 0), width: Number(d.width || 0), height: Number(d.height || 0) };
      });
  }, [annotations]);

  // Freeze-frame (DaVinci-style ripple insert): right-click a CLIP to freeze ITS frame at the
  // playhead. The clip is CUT at the playhead, a 5s still that looks IDENTICAL (inherits transform /
  // position / crop / shape) is inserted in the gap, and the continuation + EVERYTHING after (all
  // tracks + annotations) ripples +5s — like pausing the video for 5s.
  const FREEZE_DUR = 5;
  const insertFreezeRipple = useCallback((clicked: SequenceClip) => {
    if (!clicked.asset_id) return;
    const t = Number(Math.max(clicked.timeline_start + 0.05, Math.min(currentTime, clicked.timeline_end - 0.05)).toFixed(2));
    const srcT = Number((Number(clicked.source_start || 0) + sourceAdvance(clicked, t - clicked.timeline_start)).toFixed(3));
    const r = (v: number) => Number(v.toFixed(2));
    const F = FREEZE_DUR;
    setEditSequence((current) => {
      if (!current) return current;
      const tracks = current.tracks || [];
      const tIdx = tracks.findIndex((tr) => (tr.clips || []).some((c) => c.id === clicked.id));
      const freeze: SequenceClip = {
        id: makeId(), asset_id: clicked.asset_id, track: clicked.track, layer: clicked.layer,
        composition: clicked.composition, position: clicked.position ?? null,
        // a still keeps the size/place the picture had at that moment (keyframes included)
        transform: sortedKeys(clicked).length ? motionAt(clicked, t - clicked.timeline_start) : clicked.transform ?? null,
        fit: clicked.fit ?? null, opacity: clicked.opacity,
        crop: clicked.crop ?? null, shape: clicked.shape ?? null,
        timeline_start: r(t), timeline_end: r(t + F), source_start: srcT, source_end: srcT, // freeze
        role: 'freeze', label: '静止画',
      };
      const nextTracks = tracks.map((tr, i) => {
        const out: SequenceClip[] = [];
        for (const c of tr.clips || []) {
          const cs = c.timeline_start, ce = c.timeline_end;
          const isVid = Number.isFinite(c.source_end as number);
          if (cs < t - 1e-3 && ce > t + 1e-3) {
            out.push({ ...c, timeline_end: r(t), ...(isVid ? { source_end: r(Number(c.source_start || 0) + sourceAdvance(c, t - cs)) } : {}) });
            out.push({ ...c, id: makeId(), timeline_start: r(t + F), timeline_end: r(ce + F), ...(isVid ? { source_start: r(Number(c.source_start || 0) + sourceAdvance(c, t - cs)) } : {}) });
          } else if (cs >= t - 1e-3) {
            out.push({ ...c, timeline_start: r(cs + F), timeline_end: r(ce + F) });
          } else {
            out.push(c);
          }
        }
        if (i === tIdx) out.push(freeze);
        return { ...tr, clips: out };
      });
      setSelectedSequenceClipId(freeze.id);
      setSelectedSequenceClipIds([freeze.id]);
      return retimeCaptionCuts(current, { ...current, tracks: nextTracks });
    });
    setAnnotations((prev) => {
      const out: ReviewAnnotation[] = [];
      for (const a of prev) {
        const cs = a.start, ce = a.end ?? a.start;
        if (cs < t - 1e-3 && ce > t + 1e-3) {
          out.push({ ...a, end: r(t) });
          out.push({ ...a, id: makeId(), created_at: new Date().toISOString(), start: r(t + F), end: r(ce + F) });
        } else if (cs >= t - 1e-3) {
          out.push({ ...a, start: r(cs + F), end: r(ce + F) });
        } else {
          out.push(a);
        }
      }
      return out;
    });
  }, [currentTime]);

  const payload: SessionPayload = useMemo(
    () => ({
      video_path: videoPath || null,
      video_url: videoUrl || null,
      duration,
      annotations,
      sequence: editSequence,
    }),
    [annotations, duration, editSequence, videoPath, videoUrl]
  );

  // Push the pending pre-burst checkpoint into the undo stack (called when the coalesce
  // window closes, or eagerly right before an undo/redo so nothing in-flight is lost).
  const flushHistory = useCallback(() => closeOwnBurst(), []);

  useEffect(() => {
    const cur: HistEntry = { annotations, sequence: editSequence };
    if (histPrevRef.current === null) { histPrevRef.current = cur; return; }
    const prev = histPrevRef.current;
    // Programmatic restores (undo/redo/baseline/load) pre-set histPrevRef to the value they
    // apply, so this comparison sees "no change" and records nothing — no fragile flag needed.
    if (prev.annotations === annotations && prev.sequence === editSequence) return;
    // Open a coalesce window capturing the state BEFORE this burst; reset the timer on each
    // change so a continuous gesture lands as a single undo step.
    if (histCheckpointRef.current === null) histCheckpointRef.current = prev;
    histPrevRef.current = cur;
    if (histTimerRef.current) clearTimeout(histTimerRef.current);
    const closeWhenIdle = () => {
      // A slider held down (even paused mid-drag) or a number box still being typed in is one
      // gesture: it becomes one undo step when the pointer is released / the box is left.
      if (pointerHeldRef.current || isValueControl(document.activeElement, true)) {
        histTimerRef.current = setTimeout(closeWhenIdle, 300);
        return;
      }
      histTimerRef.current = null;
      closeOwnBurst();
    };
    histTimerRef.current = setTimeout(closeWhenIdle, 300);
  }, [annotations, editSequence]);
  const pointerHeldRef = useRef(false);
  useEffect(() => {
    const down = () => { pointerHeldRef.current = true; };
    const up = () => { pointerHeldRef.current = false; };
    window.addEventListener('pointerdown', down, true);
    window.addEventListener('pointerup', up, true);
    window.addEventListener('pointercancel', up, true);
    window.addEventListener('blur', up);
    return () => {
      window.removeEventListener('pointerdown', down, true);
      window.removeEventListener('pointerup', up, true);
      window.removeEventListener('pointercancel', up, true);
      window.removeEventListener('blur', up);
    };
  }, []);

  const getPoint = useCallback((event: React.PointerEvent): Point | null => {
    const stage = stageRef.current;
    if (!stage) return null;
    const stageRect = stage.getBoundingClientRect();
    const left = Number(videoContentStyle.left || 0);
    const top = Number(videoContentStyle.top || 0);
    const width = Number(videoContentStyle.width || stageRect.width);
    const height = Number(videoContentStyle.height || stageRect.height);
    return {
      x: clamp((event.clientX - stageRect.left - left) / width, 0, 1),
      y: clamp((event.clientY - stageRect.top - top) / height, 0, 1),
    };
  }, [videoContentStyle]);

  const loadSession = useCallback(async () => {
    if (!sessionQuery) return;
    try {
      const res = await fetch(`/api/v1/video-review/sessions?${sessionQuery}`, { credentials: 'include' });
      if (!res.ok) {
        // Non-fatal: keep editing with the current state rather than blocking the UI.
        console.warn('review session load failed', res.status);
        return;
      }
      const data = (await res.json()) as SessionPayload;
      const loadedAnnotations = data.annotations || [];
      const nextAnnotations = loadedAnnotations.length > 0 ? loadedAnnotations : initialAnnotations || [];
      // Only adopt a GENUINELY external change. Skip the current sync point AND any annotation
      // state we've held locally — a lagging poll echo (parent returns the pre-save annotations
      // right after we save a new blur) is a past local value, not external, so adopting it would
      // make the just-created blur "disappear then reappear". (Also covers the "vanishes after
      // 0.3s" in-flight case.)
      const nextSig = seqSig(nextAnnotations);
      if (nextSig === lastSyncedAnnSig.current || localAnnSigs.current.has(nextSig)) return;
      closeOwnBurst();
      // pre-sync the baseline so this load isn't recorded as an undoable edit
      histPrevRef.current = { annotations: nextAnnotations, sequence: histPrevRef.current?.sequence ?? null };
      lastSyncedAnnSig.current = seqSig(nextAnnotations); // adopted from parent -> not our edit to re-save
      setAnnotations(nextAnnotations);
    } catch (err) {
      // Network blip (e.g. the sandbox restarting mid-edit) must NOT crash the editor —
      // a thrown fetch() here previously surfaced as a "Failed to fetch" runtime overlay.
      console.warn('review session fetch failed (keeping current edits)', err);
    }
  }, [initialAnnotations, sessionQuery]);

  useEffect(() => {
    void loadSession();
  }, [loadSession]);

  const autoSaveRef = useRef({ save: onSaveTimeline, payload });
  autoSaveRef.current = { save: onSaveTimeline, payload };
  const failedSave = useRef<{ sequence: unknown; annotations: unknown; base: unknown } | null>(null);
  const canSaveTimeline = !!onSaveTimeline;
  const flushTimeline = useCallback(async () => {
    if (pendingSave.current) return pendingSave.current;
    const { save, payload: current } = autoSaveRef.current;
    if (!save) return;
    const snapshot = savedSequence.current;
    const task = (async () => {
      try {
        await save({ ...current, base_rev: snapshot?._rev });
        acknowledged.current = { submitted: current.sequence || null };
        lastSyncedAnnSig.current = seqSig(current.annotations);
        failedSave.current = null;
      } catch (error) {
        failedSave.current = { sequence: current.sequence, annotations: current.annotations, base: snapshot };
        throw error;
      } finally {
        pendingSave.current = null;
        setSaveEpoch(n => n + 1);
      }
    })();
    pendingSave.current = task;
    return task;
  }, []);

  const saveSession = useCallback(async () => {
    if (!videoPath && !videoUrl) {
      toast.error('動画パスかURLを指定してください');
      return;
    }
    setIsSaving(true);
    try {
      const res = await fetch('/api/v1/video-review/sessions', {
        method: 'POST',
        credentials: 'include',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify(payload),
      });
      if (!res.ok) throw new Error(await res.text());
      await flushTimeline();
      toast.success('レビュー情報を保存しました');
    } catch (error) {
      toast.error('保存に失敗しました', { description: String(error).slice(0, 180) });
    } finally {
      setIsSaving(false);
    }
  }, [flushTimeline, payload, videoPath, videoUrl]);

  // Sequence and annotation changes share one ordered stream of saves. Only the server
  // acknowledgement advances the base; later edits schedule their own save after that.
  useEffect(() => {
    if (!canSaveTimeline || pendingSave.current || gestureActive) return;
    const failed = failedSave.current;
    if (failed && failed.sequence === editSequence && failed.annotations === annotations && failed.base === savedSequence.current) return;
    if (seqSig(editSequence) === seqSig(savedSequence.current) && seqSig(annotations) === lastSyncedAnnSig.current) return;
    const timer = window.setTimeout(() => {
      void flushTimeline().catch(error => toast.error('タイムラインを保存できませんでした', { description: String(error).slice(0, 160) }));
    }, inCall ? 250 : 1200);
    return () => window.clearTimeout(timer);
  }, [editSequence, annotations, saveEpoch, gestureActive, flushTimeline, canSaveTimeline, inCall]);

  const makeDraftAnnotation = useCallback(
    (annotation: Omit<ReviewAnnotation, 'id' | 'intent' | 'note' | 'start' | 'end' | 'created_at'>, intentArg: Intent = 'blur'): DraftAnnotation => {
      const fallbackStart = effectiveDrawStart;
      const fallbackEnd = Number(Math.min(duration || fallbackStart + 1, fallbackStart + 1).toFixed(2));
      const start = Math.min(fallbackStart, fallbackEnd);
      const end = Math.max(fallbackStart, fallbackEnd);
      return {
        ...annotation,
        intent: intentArg,
        note: null,
        start,
        end: end > start ? end : start + 0.5,
      };
    },
    [duration, effectiveDrawStart]
  );

  useEffect(() => {
    if (!timelineResizeStart) return;
    const moveResize = (event: PointerEvent) => {
      const delta = timelineResizeStart.clientY - event.clientY;
      setTimelineHeight(clamp(timelineResizeStart.height + delta, 180, Math.max(520, window.innerHeight - 220)));
    };
    const stopResize = () => setTimelineResizeStart(null);
    window.addEventListener('pointermove', moveResize);
    window.addEventListener('pointerup', stopResize);
    window.addEventListener('pointercancel', stopResize);
    return () => {
      window.removeEventListener('pointermove', moveResize);
      window.removeEventListener('pointerup', stopResize);
      window.removeEventListener('pointercancel', stopResize);
    };
  }, [timelineResizeStart]);

  const selectAnnotation = useCallback((id: string, additive = false) => {
    setSelectedSequenceClipId(null);
    setSelectedSequenceClipIds([]);
    setSelectedIds((current) => {
      if (!additive) return [id];
      return current.includes(id) ? current.filter((item) => item !== id) : [...current, id];
    });
    setSelectedId((current) => {
      if (!additive) return id;
      return current === id ? null : id;
    });
  }, []);

  // 会話欄の @ を押した後に選んだクリップを、その会話の入力欄のカーソルの所に @… として入れる（選んだだけでは入れない）
  const mentionClip = useCallback((_projectId: string, id: string) => {
    const seq = editSequenceRef.current;
    for (const track of seq?.tracks || []) {
      const clip = (track.clips || []).find((c) => c.id === id);
      if (!clip) continue;
      const kind = track.type === 'audio' ? 'audio' : (track.type === 'caption' || clip.track === 'caption') ? 'caption'
        : (track.type === 'effect' || isRegionEffect(clip)) ? 'effect' : 'video';
      const lane = computeClipLanes(seq?.tracks || []).get(String(clip.id))?.layer ?? null;
      const { label, detail } = describeClipMention(clip, kind, lane, kind === 'effect' ? regionLabel(clip) : null);
      useClipMentionStore.getState().pick({ label, detail });
      return;
    }
  }, []);
  useEffect(() => {
    useEditorPresence.getState().enter();
    return () => { useEditorPresence.getState().leave(); useClipMentionStore.getState().stop(); };
  }, []);

  const selectSequenceClip = useCallback((id: string, additive = false) => {
    const mentionFor = useClipMentionStore.getState().picking;
    if (mentionFor) mentionClip(mentionFor, id);
    setInlineCaption(current => current?.id === id && !additive ? current : null);
    setWordSelection(null);
    setSelectedId(null);
    setSelectedIds([]);
    setSelectedSequenceClipIds((current) => {
      if (!additive) return [id];
      return current.includes(id) ? current.filter((item) => item !== id) : [...current, id];
    });
    setSelectedSequenceClipId((current) => {
      if (!additive) return id;
      return current === id ? null : id;
    });
  }, [mentionClip]);

  const clearSelection = useCallback(() => {
    setSelectedId(null);
    setSelectedIds([]);
    setSelectedSequenceClipId(null);
    setSelectedSequenceClipIds([]);
  }, []);

  const callClipNumbers = useCallEditor({
    room: roomId, content: contentId, editorRev: initialSequence?._rev,
    ready: inCall && !gestureActive && !pendingSave.current && !danReplayingRef.current &&
      selectedSequenceClipIds.length <= 1 && seqSig(editSequence) === seqSig(initialSequence),
    playing, seekRev, selected: selectedSequenceClipId,
    position: () => Math.min(contentDuration, Math.max(0, liveTimeRef.current)),
    seek: seconds => seekTimeline(seconds, true),
    play: setPlaying,
    select: id => {
      if (id) selectSequenceClip(id);
      else clearSelection();
      if (!id && liveTimeRef.current > 0) return;
      requestAnimationFrame(() => {
        timelineScrollRef.current?.querySelector(id ? `[data-clip-id="${CSS.escape(id)}"]` : '[data-clip-id][title^="1番 "]')
          ?.scrollIntoView({block:'nearest', inline:'nearest'});
      });
    },
    refresh: () => { void onExternalEditRef.current?.(); },
  });

  const confirmPendingAnnotation = useCallback(() => {
    if (!pendingAnnotation) return;
    const next: ReviewAnnotation = {
      ...pendingAnnotation,
      id: makeId(),
      created_at: new Date().toISOString(),
    };
    setAnnotations((prev) => [...prev, next]);
    setSelectedId(next.id);
    setSelectedIds([next.id]);
    setPendingAnnotation(null);
  }, [pendingAnnotation]);

  // Commit an annotation immediately on draw — no "タイムラインに追加" step. Selected so the
  // options show right away; deletable with Delete. The clip is ANCHORED AT THE PLAYHEAD (red
  // line) with a short default span (NOT the whole clip / not [0,playhead]). Trim start/end on
  // the timeline, or with the "開始/終了＝再生位置" buttons.
  const commitAnnotation = useCallback(
    (annotation: Omit<ReviewAnnotation, 'id' | 'intent' | 'note' | 'start' | 'end' | 'created_at'>, intentArg: Intent = 'blur', span = DEFAULT_ANN_SPAN) => {
      const draft = makeDraftAnnotation(annotation, intentArg);
      const maxDur = contentDuration > 0 ? contentDuration : effectiveDrawStart + span;
      const start = Number(clamp(effectiveDrawStart, 0, Math.max(0, maxDur - 0.1)).toFixed(2));
      const end = Number(clamp(start + span, start + 0.1, maxDur).toFixed(2));
      const next: ReviewAnnotation = {
        ...draft,
        id: makeId(),
        created_at: new Date().toISOString(),
        start,
        end,
      };
      setAnnotations((prev) => [...prev, next]);
      setSelectedId(next.id);
      setSelectedIds([next.id]);
      setPendingAnnotation(null);
      if (intentArg === 'comment') setFocusNoteId(next.id);
    },
    [contentDuration, effectiveDrawStart, makeDraftAnnotation]
  );

  // 「+ クリップ」: 再生位置に5秒の空のクリップを足し、選んだ状態にする。右の欄で、AIで作る時のモデルと指示を決める
  // （2026-11-12 本人「クリップを追加した時に、その長さの動画を作れるモデルを選んでプロンプトを打つと AI 動画が生成される」）。
  const addAiClip = useCallback(() => {
    const start = Number(Math.max(0, currentTime).toFixed(2));
    const next: ReviewAnnotation = {
      id: makeId(),
      kind: 'note',
      intent: 'generate',
      label: null,
      note: '',
      start,
      end: Number((start + 5).toFixed(2)),
      data: { mode: 'find', model: AI_VIDEO_MODELS[0].id },
      created_at: new Date().toISOString(),
    };
    setAnnotations((prev) => [...prev, next]);
    setSelectedId(next.id);
    setSelectedIds([next.id]);
    setPendingAnnotation(null);
    setFocusNoteId(next.id);
  }, [currentTime]);

  const updateSelected = useCallback((patch: Partial<ReviewAnnotation>) => {
    if (!selectedId) return;
    setAnnotations((prev) => prev.map((a) => (a.id === selectedId ? { ...a, ...patch } : a)));
  }, [selectedId]);

  // Manual keyframe blur: add/replace the keyframe at the current playhead with `box`. Dragging the
  // box on the preview writes a keyframe at the red line; the box interpolates between keyframes.
  const upsertKeyframe = useCallback((annId: string, box: { x: number; y: number; width: number; height: number }) => {
    const tt = Number(currentTime.toFixed(2));
    setAnnotations((prev) => prev.map((a) => {
      if (a.id !== annId) return a;
      const d = (a.data || {}) as { keyframes?: Keyframe[] };
      const kfs: Keyframe[] = Array.isArray(d.keyframes) ? [...d.keyframes] : [];
      const nk: Keyframe = { t: tt, x: box.x, y: box.y, width: box.width, height: box.height };
      const idx = kfs.findIndex((k) => Math.abs(k.t - tt) < 0.05);
      if (idx >= 0) kfs[idx] = nk; else kfs.push(nk);
      kfs.sort((p, q) => p.t - q.t);
      return { ...a, data: { ...(a.data as object), keyframes: kfs, kfMode: true, track: false } };
    }));
  }, [currentTime]);

  const removeKeyframe = useCallback((annId: string, t: number) => {
    setAnnotations((prev) => prev.map((a) => {
      if (a.id !== annId) return a;
      const d = (a.data || {}) as { keyframes?: Keyframe[] };
      const kfs = (Array.isArray(d.keyframes) ? d.keyframes : []).filter((k) => Math.abs(k.t - t) > 0.001);
      return { ...a, data: { ...(a.data as object), keyframes: kfs } };
    }));
  }, []);

  // Drag the blur box on the preview (move / resize). Each pointer move writes the keyframe at the
  // current playhead, so the box follows the cursor and the keyframe is set on release.
  const startBlurBoxDrag = useCallback((event: React.PointerEvent, a: ReviewAnnotation, mode: 'move' | 'resize') => {
    event.stopPropagation();
    event.preventDefault();
    selectAnnotation(a.id);
    const stage = stageRef.current?.getBoundingClientRect();
    if (!stage || !stage.width || !stage.height) return;
    const d = (a.data || {}) as { x?: number; y?: number; width?: number; height?: number; keyframes?: Keyframe[] };
    const cur = (d.keyframes && d.keyframes.length ? keyframeBoxAt(d.keyframes, currentTime) : null)
      || { x: Number(d.x || 0), y: Number(d.y || 0), width: Number(d.width || 0.1), height: Number(d.height || 0.1) };
    const startX = event.clientX;
    const startY = event.clientY;
    const move = (ev: PointerEvent) => {
      const dx = (ev.clientX - startX) / stage.width;
      const dy = (ev.clientY - startY) / stage.height;
      const nb = mode === 'move'
        ? { x: clamp(cur.x + dx, 0, 1 - cur.width), y: clamp(cur.y + dy, 0, 1 - cur.height), width: cur.width, height: cur.height }
        : { x: cur.x, y: cur.y, width: clamp(cur.width + dx, 0.02, 1 - cur.x), height: clamp(cur.height + dy, 0.02, 1 - cur.y) };
      upsertKeyframe(a.id, nb);
    };
    const up = () => {
      window.removeEventListener('pointermove', move);
      window.removeEventListener('pointerup', up);
      window.removeEventListener('pointercancel', up);
    };
    window.addEventListener('pointermove', move);
    window.addEventListener('pointerup', up);
    window.addEventListener('pointercancel', up);
  }, [currentTime, selectAnnotation, upsertKeyframe]);

  // ── タイムラインに書いた指示を、送った時からダンに動かす（2026-11-14 本人「いちいちチャットに送信しなくても、
  // 送信されたタイミングから実行が順次始まっていく。別々に始まるけど、エディターの中のダンは全体を把握している」）──
  // 1つ送るごとに、右の「ダンと制作」の部屋の並行作業が1つ始まる（app/services/editor_instructions.py）。
  // 指示はタイムラインに残り、色と札で「順番待ち・作業中・済み」が分かる。済んだ指示は本人が消す。
  const sendInstruction = useCallback(async (ann: ReviewAnnotation): Promise<boolean> => {
    if (!roomId || !contentId) { toast.error('この画面からは指示を送れません'); return false; }
    if (!(ann.note || '').trim()) { toast.error('ダンにやってほしいことを書いてください'); return false; }
    setSendingId(ann.id);
    try {
      const res = await fetch(`/api/v1/production-assets/contents/${encodeURIComponent(contentId)}/instructions`, {
        method: 'POST', credentials: 'include', headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ room_id: roomId, annotation: ann }),
      });
      if (!res.ok) throw new Error((await res.text()).slice(0, 200));
      const out = await res.json() as { job_id: string };
      setInstrJobs((m) => ({ ...m, [out.job_id]: { state: 'queued', label: '送信済み', active: true } }));
      setAnnotations((prev) => prev.map((a) => (a.id === ann.id
        ? { ...a, data: { ...(a.data || {}), job_id: out.job_id, sent_at: new Date().toISOString() } }
        : a)));
      return true;
    } catch (error) {
      toast.error('指示を送れませんでした', { description: String(error).slice(0, 180) });
      return false;
    } finally {
      setSendingId(null);
    }
  }, [roomId, contentId]);
  const instrJobIdsKey = useMemo(() => annotations
    .map((a) => (a.data as InstrData | undefined)?.job_id)
    .filter((j): j is string => !!j)
    .sort()
    .join(','), [annotations]);
  useEffect(() => {
    if (!instrJobIdsKey) return;
    let alive = true;
    let timer: number | null = null;
    const poll = async () => {
      // 済んだ物は1回読めば足りる。動いている物が残っている間だけ3秒ごとに読む
      const ids = instrJobIdsKey.split(',').filter((id) => !instrJobsRef.current[id] || instrJobsRef.current[id].active);
      if (ids.length) {
        try {
          const res = await fetch(`/api/v1/production-assets/instructions/status?job_ids=${encodeURIComponent(ids.join(','))}`, { credentials: 'include' });
          if (res.ok) {
            const body = await res.json() as { jobs: Array<InstrJob & { job_id: string }> };
            if (alive && body.jobs.length) {
              setInstrJobs((m) => {
                const next = { ...m };
                for (const j of body.jobs) next[j.job_id] = { state: j.state, label: j.label, active: j.active, progress: j.progress, result: j.result };
                return next;
              });
            }
          }
        } catch { /* 次の回にまた読む */ }
      }
      if (alive && instrJobIdsKey.split(',').some((id) => !instrJobsRef.current[id] || instrJobsRef.current[id].active)) {
        timer = window.setTimeout(poll, 3000);
      }
    };
    void poll();
    return () => { alive = false; if (timer != null) window.clearTimeout(timer); };
  }, [instrJobIdsKey]);

  // ── 選んだクリップへのコメント（2026-11-25 本人「ピンという項目いらない。代わりにクリップを選択したらそれに対して
  // コメントできるようにして修正指示が出せるように」）──
  // コメント1つ = kind 'clip' の指示1つ（data.clip_ids に選んでいたクリップ、data.at に絵を撮る時刻）。送ると
  // ほかの指示と同じく作品の部屋の並行作業が1つ始まり（sendInstruction）、進み具合はクリップの右上の印と、選んだ時の欄に出る。
  const [clipCommentDraft, setClipCommentDraft] = useState<{ key: string; text: string }>({ key: '', text: '' });
  const [clipCommentSending, setClipCommentSending] = useState(false);
  const clipCommentsByClip = useMemo(() => {
    const m = new Map<string, ReviewAnnotation[]>();
    for (const a of annotations) {
      if (a.kind !== 'clip') continue;
      for (const id of ((a.data as { clip_ids?: string[] } | undefined)?.clip_ids || [])) {
        const list = m.get(String(id)) || [];
        list.push(a);
        m.set(String(id), list);
      }
    }
    return m;
  }, [annotations]);
  const clipCommentState = useMemo(() => {
    const m = new Map<string, ClipCommentState>();
    for (const [id, list] of clipCommentsByClip) {
      // 解決済みにしたコメントは印に数えない（チェックを押すと消える）
      const jobs = list.filter((a) => !(a.data as { resolved?: boolean } | undefined)?.resolved)
        .map((a) => instrJobOf(a, instrJobs)).filter((j): j is InstrJob => !!j);
      if (!jobs.length) continue;
      m.set(id, jobs.some((j) => j.active) ? 'active' : jobs[jobs.length - 1].state === 'completed' ? 'done' : 'failed');
    }
    return m;
  }, [clipCommentsByClip, instrJobs]);
  // 緑のチェックを押した時: そのクリップの、もう作業の終わったコメントを解決済みにする（記録と結果は残し、印と欄から外す）
  const resolveClipComments = useCallback((clipId: string) => {
    const ids = new Set((clipCommentsByClip.get(clipId) || [])
      .filter((a) => !instrJobOf(a, instrJobs)?.active)
      .map((a) => a.id));
    if (!ids.size) return;
    const at = new Date().toISOString();
    setAnnotations((prev) => prev.map((a) => (ids.has(a.id)
      ? { ...a, data: { ...(a.data || {}), resolved: true, resolved_at: at } }
      : a)));
  }, [clipCommentsByClip, instrJobs]);
  const sendClipComment = useCallback(async (clipIds: string[], text: string): Promise<boolean> => {
    const note = text.trim();
    if (!note) { toast.error('ダンに直してほしいことを書いてください'); return false; }
    const clips = clipIds
      .map((id) => allSequenceClips.find((c) => c.id === id))
      .filter((c): c is SequenceClip => !!c);
    if (!clips.length) return false;
    const start = Math.min(...clips.map((c) => c.timeline_start));
    const end = Math.max(...clips.map((c) => c.timeline_end));
    const now = liveTimeRef.current;
    const at = now >= start && now <= end ? now : (start + end) / 2;
    const ann: ReviewAnnotation = {
      id: `cc_${Date.now().toString(36)}${Math.random().toString(36).slice(2, 6)}`,
      kind: 'clip',
      intent: 'comment',
      label: 'comment',
      note,
      start: Number(start.toFixed(2)),
      end: Number(end.toFixed(2)),
      data: { clip_ids: clips.map((c) => c.id), at: Number(at.toFixed(2)) },
      created_at: new Date().toISOString(),
    };
    setClipCommentSending(true);
    setAnnotations((prev) => [...prev, ann]);
    try {
      const ok = await sendInstruction(ann);
      // 送れなかったコメントは残さない（書いた言葉は欄に残したまま）
      if (!ok) setAnnotations((prev) => prev.filter((a) => a.id !== ann.id));
      return ok;
    } finally {
      setClipCommentSending(false);
    }
  }, [allSequenceClips, sendInstruction]);
  const removeClipComment = useCallback((id: string) => {
    setAnnotations((prev) => prev.filter((a) => a.id !== id));
  }, []);

  // Per-clip 実行 (生成/ダンに指示): dispatch this one instruction clip to Dan and reflect it.
  const [executingId, setExecutingId] = useState<string | null>(null);
  const runExecuteClip = useCallback(async (ann: ReviewAnnotation) => {
    const handler = ann.intent === 'generate' ? onGenerateClip : onExecuteClip;
    if (!handler) return;
    setExecutingId(ann.id);
    try {
      const ok = await handler(ann);
      // 一過性の指示クリップ（生成/コメント）は受付成功で役目を終えるので消す（false=受付失敗なら残す）。
      // 削除は annotation autosave に乗るのでサーバー側タイムラインからも消える。
      if (ok !== false) {
        setAnnotations((prev) => prev.filter((a) => a.id !== ann.id));
        clearSelection();
      }
    } finally {
      setExecutingId(null);
    }
  }, [onExecuteClip, onGenerateClip, clearSelection]);

  // 追従ぼかし: run the tracker on a drawn box; store its per-frame path (track_boxes) on the
  // annotation so the preview animates the blur box along the moving object (real tracking).
  const [trackingId, setTrackingId] = useState<string | null>(null);
  const runTrackBlur = useCallback(async (ann: ReviewAnnotation) => {
    if (!onTrackBlur || ann.kind !== 'rect') return;
    const d = (ann.data || {}) as { x?: number; y?: number; width?: number; height?: number };
    setTrackingId(ann.id);
    try {
      // anchor = the playhead frame the box was drawn on; scan the WHOLE clip so tracking can
      // discover the time range the text is visible (track-first: that range becomes the clip).
      const scanEnd = contentDuration > 0 ? contentDuration : 0;
      const r = await onTrackBlur(
        { x: Number(d.x || 0), y: Number(d.y || 0), width: Number(d.width || 0), height: Number(d.height || 0) },
        Number(currentTime || 0),
        0,
        scanEnd,
      );
      const hasPath = r.found && r.boxes && Object.keys(r.boxes).length > 0;
      setAnnotations((prev) => prev.map((a) => {
        if (a.id !== ann.id) return a;
        const nextStart = hasPath && typeof r.t_start === 'number' ? Number(r.t_start.toFixed(2)) : a.start;
        const nextEnd = hasPath && typeof r.t_end === 'number' ? Number(r.t_end.toFixed(2)) : a.end;
        return {
          ...a,
          // track-first: the tracked range DEFINES the clip span.
          start: nextStart,
          end: nextEnd,
          data: { ...(a.data as object), track: true, track_boxes: r.boxes || {}, track_text: r.text || '' },
        };
      }));
    } finally {
      setTrackingId(null);
    }
  }, [onTrackBlur, currentTime, contentDuration]);

  const updatePending = useCallback((patch: Partial<DraftAnnotation>) => {
    setPendingAnnotation((current) => (current ? { ...current, ...patch } : current));
  }, []);

  const updatePendingTime = useCallback((start: number, end: number) => {
    const maxDuration = duration || Math.max(end, start + 0.1);
    const nextStart = Number(clamp(start, 0, maxDuration).toFixed(2));
    const nextEnd = Number(clamp(end, nextStart + 0.1, maxDuration).toFixed(2));
    setPendingAnnotation((current) => (current ? { ...current, start: nextStart, end: nextEnd } : current));
  }, [duration]);

  const deleteSelected = useCallback(() => {
    const annotationIds = selectedIds.length > 0 ? selectedIds : selectedId ? [selectedId] : [];
    const clipIds = selectedSequenceClipIds.length > 0 ? selectedSequenceClipIds : selectedSequenceClipId ? [selectedSequenceClipId] : [];
    if (annotationIds.length === 0 && clipIds.length === 0) return;
    if (annotationIds.length > 0) {
      const selectedSet = new Set(annotationIds);
      setAnnotations((prev) => prev.filter((a) => !selectedSet.has(a.id)));
    }
    if (clipIds.length > 0) {
      const selectedSet = new Set(clipIds);
      setEditSequence((current) => {
        if (!current) return current;
        const allClips = (current.tracks || []).flatMap((t) => t.clips || []);
        // With A/V link on, deleting a clip also deletes its linked partner.
        if (linkAV) {
          const linkIds = new Set(allClips.filter((c) => selectedSet.has(c.id) && c.link_id).map((c) => c.link_id));
          allClips.forEach((c) => { if (c.link_id && linkIds.has(c.link_id)) selectedSet.add(c.id); });
        }
        const tracks = (current.tracks || []).map((track) => ({
          ...track,
          clips: (track.clips || []).filter((clip) => !selectedSet.has(clip.id)),
        }));
        const nextDuration = Math.max(0, ...tracks.flatMap((track) => (track.clips || []).map((clip) => clip.timeline_end || 0)));
        return { ...current, duration: Number(nextDuration.toFixed(3)), tracks };
      });
    }
    clearSelection();
  }, [clearSelection, linkAV, selectedId, selectedIds, selectedSequenceClipId, selectedSequenceClipIds, nativeShell, nativeSend]);

  // Ripple delete: remove the selected clip(s) (+ A/V-link partners) and close the gap ONLY on
  // each affected lane (same track+layer) — later clips on that lane slide left to fill the
  // hole. Clips on OTHER lanes are left exactly where they are (a clip that merely overlaps in
  // time is NOT touched). Each remaining clip shifts left by the total duration of deleted
  // clips that ended before it on its own lane, so multiple deletions and clips between them
  // are handled correctly.
  const rippleDelete = useCallback(() => {
    const clipIds = selectedSequenceClipIds.length > 0 ? selectedSequenceClipIds : selectedSequenceClipId ? [selectedSequenceClipId] : [];
    if (clipIds.length === 0) { deleteSelected(); return; }
    // 詰める（リップル）が ON でメインの段のクリップを消す時は、全部の段を詰める（上の字幕・モザイクも一緒に消え、
    // 後ろの字幕もずれない）。メイン以外の選んだクリップは、その段だけ詰める前のやり方。
    if (rippleOn && mainLayer !== null && editSequence) {
      const lanesNow = computeClipLanes(editSequence.tracks || []);
      const allNow = (editSequence.tracks || []).flatMap((t) => t.clips || []);
      const isMainId = (id: string) => { const l = lanesNow.get(String(id)); return l?.zone === 'visual' && l.layer === mainLayer; };
      const want = new Set(clipIds);
      if (linkAV) {
        const linkIds = new Set(allNow.filter((c) => want.has(c.id) && c.link_id).map((c) => c.link_id));
        allNow.forEach((c) => { if (c.link_id && linkIds.has(c.link_id)) want.add(c.id); });
      }
      const mainIds = Array.from(want).filter(isMainId);
      if (mainIds.length > 0) {
        const mainLinks = new Set(allNow.filter((c) => mainIds.includes(c.id) && c.link_id).map((c) => c.link_id));
        const rest = new Set(Array.from(want).filter((id) => !isMainId(id) && !allNow.some((c) => c.id === id && c.link_id && mainLinks.has(c.link_id))));
        const pruned = rest.size ? { ...editSequence, tracks: (editSequence.tracks || []).map((t) => ({ ...t, clips: (t.clips || []).filter((c) => !rest.has(c.id)) })) } : editSequence;
        const res = rippleDeleteMain(pruned, annotations, mainIds);
        setEditSequence(retimeCaptionCuts(editSequence, res.seq));
        setAnnotations(res.anns);
        clearSelection();
        return;
      }
    }
    setEditSequence((current) => {
      if (!current) return current;
      const r = (v: number) => Number(v.toFixed(2));
      const eps = 0.01;
      const del = new Set(clipIds);
      const lanes = computeClipLanes(current.tracks || []);
      const laneKey = (c: SequenceClip) => laneKeyOf(lanes, c.id);
      const allClips = (current.tracks || []).flatMap((t) => (t.clips || []).map((c) => ({ ...c, track: c.track || t.type })));
      if (linkAV) {
        const linkIds = new Set(allClips.filter((c) => del.has(c.id) && c.link_id).map((c) => c.link_id));
        allClips.forEach((c) => { if (c.link_id && linkIds.has(c.link_id)) del.add(c.id); });
      }
      const delClips = allClips.filter((c) => del.has(c.id));
      if (delClips.length === 0) return current;
      // group the deleted clips' durations by lane
      const delByLane = new Map<string, Array<{ end: number; dur: number }>>();
      for (const c of delClips) {
        const k = laneKey(c);
        if (!delByLane.has(k)) delByLane.set(k, []);
        delByLane.get(k)!.push({ end: c.timeline_end, dur: c.timeline_end - c.timeline_start });
      }
      const tracks = (current.tracks || []).map((track) => {
        const out: SequenceClip[] = [];
        for (const c of track.clips || []) {
          if (del.has(c.id)) continue; // removed
          const dels = delByLane.get(laneKey(c));
          if (!dels) { out.push(c); continue; } // lane untouched
          // shift left by the total deleted duration that sat before this clip on the same lane
          const shift = dels.reduce((s, d) => s + (d.end <= c.timeline_start + eps ? d.dur : 0), 0);
          out.push(shift > eps ? { ...c, timeline_start: r(c.timeline_start - shift), timeline_end: r(c.timeline_end - shift) } : c);
        }
        return { ...track, clips: out };
      });
      const nextDuration = Math.max(0, ...tracks.flatMap((t) => (t.clips || []).map((c) => c.timeline_end || 0)));
      return retimeCaptionCuts(current, { ...current, duration: Number(nextDuration.toFixed(3)), tracks });
    });
    clearSelection();
  }, [clearSelection, deleteSelected, linkAV, selectedSequenceClipId, selectedSequenceClipIds, rippleOn, mainLayer, editSequence, annotations]);

  // Q / W（Premiere と同じ）: 赤線の所にあるメインのクリップの、頭から赤線まで（Q）・赤線から終わりまで（W）を切って詰める。
  const rippleTrimToPlayhead = useCallback((which: 'start' | 'end') => {
    if (!editSequence || mainLayer === null) return;
    const t = liveTimeRef.current;
    const lanesNow = computeClipLanes(editSequence.tracks || []);
    const allNow = (editSequence.tracks || []).flatMap((tr) => tr.clips || []);
    const head = allNow.find((c) => {
      const l = lanesNow.get(String(c.id));
      return l?.zone === 'visual' && l.layer === mainLayer && t > c.timeline_start + 0.05 && t < c.timeline_end - 0.05;
    });
    if (!head) { toast.message('赤線の所にメインのクリップがありません'); return; }
    const ids = [head.id, ...(head.link_id ? allNow.filter((c) => c.id !== head.id && c.link_id === head.link_id).map((c) => c.id) : [])];
    setPlaying(false);
    const d = which === 'start' ? t - head.timeline_start : t - head.timeline_end;
    const res = rippleTrim(editSequence, annotations, ids, which, d, lanesNow, mainLayer);
    setEditSequence(retimeCaptionCuts(editSequence, res.seq));
    setAnnotations(res.anns);
    // Q は頭を詰めたので、赤線をつなぎ目（クリップの頭）へ戻す
    if (which === 'start') seekTimeline(head.timeline_start);
  }, [annotations, editSequence, mainLayer, seekTimeline]);

  // メインの段の隙間を詰める（右クリックの「この隙間を詰める」「隙間を全部詰める」）
  const closeGaps = useCallback((only?: [number, number]) => {
    if (!editSequence || mainLayer === null) return;
    const res = closeMainGaps(editSequence, annotations, computeClipLanes(editSequence.tracks || []), mainLayer, only);
    if (res.closed <= 0) { toast.message('メインの段に隙間はありません'); return; }
    setEditSequence(retimeCaptionCuts(editSequence, res.seq));
    setAnnotations(res.anns);
  }, [annotations, editSequence, mainLayer]);

  // Cut at the playhead: every targeted clip the playhead crosses becomes two clips that
  // join exactly at `t` with continuous source ranges (no frame gained/lost). With a
  // selection we cut only those clips (+ their A/V-link partner); with no selection we cut
  // every clip under the playhead. Each pair of right-halves gets a fresh shared link_id so
  // A/V partners stay paired on both sides of the cut. Total duration is unchanged.
  const splitClipAtTime = useCallback((t: number, clipIds?: Set<string>, locked?: Set<string>) => {
    setEditSequence((current) => {
      if (!current) return current;
      const r = (v: number) => Number(v.toFixed(2));
      const inside = (c: SequenceClip) => t > c.timeline_start + 0.05 && t < c.timeline_end - 0.05;
      const allClips = (current.tracks || []).flatMap((tr) => tr.clips || []);
      let targets: Set<string>;
      if (clipIds && clipIds.size > 0) {
        targets = new Set(clipIds);
        if (linkAV) {
          const linkIds = new Set(allClips.filter((c) => targets.has(c.id) && c.link_id).map((c) => c.link_id));
          allClips.forEach((c) => { if (c.link_id && linkIds.has(c.link_id)) targets.add(c.id); });
        }
      } else {
        // 何も選んでいない時は、その時刻の全部の段を切る（鍵を掛けた段は切らない）
        const lanesNow = locked && locked.size ? computeClipLanes(current.tracks || []) : null;
        const open = (c: SequenceClip) => { const l = lanesNow?.get(String(c.id)); return !l || !locked!.has(`${l.zone}-${l.layer}`); };
        targets = new Set(allClips.filter((c) => inside(c) && open(c)).map((c) => c.id));
      }
      if (targets.size === 0) return current;
      const rightLink = new Map<string, string>(); // original link_id -> new link_id for right halves
      let cut = 0;
      const tracks = (current.tracks || []).map((track) => {
        const out: SequenceClip[] = [];
        for (const c of track.clips || []) {
          if (!(targets.has(c.id) && inside(c))) { out.push(c); continue; }
          cut += 1;
          const d = t - c.timeline_start;
          const isAV = Number.isFinite(c.source_end as number);
          let newLink: string | undefined;
          if (c.link_id) {
            newLink = rightLink.get(c.link_id);
            if (!newLink) { newLink = `lk_${makeId()}`; rightLink.set(c.link_id, newLink); }
          }
          out.push({ ...c, timeline_end: r(t), ...(isAV ? { source_end: r(Number(c.source_start || 0) + sourceAdvance(c, d)) } : {}) });
          // 動きのキーはクリップの頭からの秒なので、右側は切った所からの秒に直す
          const keys = c.motion_keys && c.motion_keys.length ? { motion_keys: c.motion_keys.map((k) => ({ ...k, t: Number((k.t - d).toFixed(4)) })) } : {};
          out.push({ ...c, id: `${c.id}__s_${makeId()}`, timeline_start: r(t),
            ...(isAV ? { source_start: r(Number(c.source_start || 0) + sourceAdvance(c, d)) } : {}),
            ...(newLink ? { link_id: newLink } : {}), ...keys });
        }
        return { ...track, clips: out };
      });
      if (cut === 0) return current;
      return retimeCaptionCuts(current, { ...current, tracks });
    });
  }, [linkAV, nativeShell, nativeSend]);

  // Split a blur/instruction annotation at time t into two, partitioning its keyframes / tracked
  // path so each half keeps the right boxes (so ぼかしクリップ can be cut like any other clip).
  const splitAnnotationAtTime = useCallback((t: number, annIds: Set<string>) => {
    const rr = (v: number) => Number(v.toFixed(2));
    setAnnotations((prev) => {
      const out: ReviewAnnotation[] = [];
      for (const a of prev) {
        const en = a.end ?? a.start + 0.5;
        if (!annIds.has(a.id) || !(t > a.start + 0.05 && t < en - 0.05)) { out.push(a); continue; }
        const d = (a.data || {}) as { keyframes?: Keyframe[]; track_boxes?: Record<string, number[]> };
        const atT = d.keyframes && d.keyframes.length ? keyframeBoxAt(d.keyframes, t) : null;
        const dedupSort = (ks: Keyframe[]) => ks
          .filter((k, i, arr) => arr.findIndex((x) => Math.abs(x.t - k.t) < 0.01) === i)
          .sort((p, q) => p.t - q.t);
        const leftKf = d.keyframes ? dedupSort([...d.keyframes.filter((k) => k.t <= t), ...(atT ? [{ t: rr(t), ...atT }] : [])]) : undefined;
        const rightKf = d.keyframes ? dedupSort([...(atT ? [{ t: rr(t), ...atT }] : []), ...d.keyframes.filter((k) => k.t >= t)]) : undefined;
        const partBoxes = (keep: (n: number) => boolean) => {
          if (!d.track_boxes) return undefined;
          const o: Record<string, number[]> = {};
          for (const k of Object.keys(d.track_boxes)) if (keep(Number(k))) o[k] = d.track_boxes[k];
          return o;
        };
        out.push({ ...a, end: rr(t), data: { ...d, ...(leftKf ? { keyframes: leftKf } : {}), ...(d.track_boxes ? { track_boxes: partBoxes((n) => n <= t) } : {}) } });
        out.push({ ...a, id: makeId(), created_at: new Date().toISOString(), start: rr(t), data: { ...d, ...(rightKf ? { keyframes: rightKf } : {}), ...(d.track_boxes ? { track_boxes: partBoxes((n) => n >= t) } : {}) } });
      }
      return out;
    });
  }, []);

  const splitAtPlayhead = useCallback(() => {
    const annIds = new Set(selectedIds.length > 0 ? selectedIds : selectedId ? [selectedId] : []);
    const clipIds = new Set(selectedSequenceClipIds.length > 0 ? selectedSequenceClipIds : selectedSequenceClipId ? [selectedSequenceClipId] : []);
    if (annIds.size > 0) splitAnnotationAtTime(currentTime, annIds);
    // Split clips when clips are selected, or (default) when nothing at all is selected.
    if (clipIds.size > 0 || annIds.size === 0) splitClipAtTime(currentTime, clipIds, lockedLanes);
  }, [currentTime, selectedId, selectedIds, selectedSequenceClipId, selectedSequenceClipIds, splitAnnotationAtTime, splitClipAtTime, lockedLanes]);

  // After undo/redo the selection stays on what still exists, so the side panel (サイズ・位置 etc.)
  // stays open on the clip being adjusted (11/17 本人: 位置・サイズを直して Ctrl+Z で戻したい).
  const keepLiveSelection = useCallback((restored: HistSnapshot) => {
    const clipIds = new Set<string>();
    for (const track of restored.sequence?.tracks || []) for (const c of track.clips || []) clipIds.add(String(c.id));
    const annIds = new Set(restored.annotations.map((a) => a.id));
    setSelectedSequenceClipId((id) => (id && clipIds.has(id) ? id : null));
    setSelectedSequenceClipIds((ids) => ids.filter((id) => clipIds.has(id)));
    setSelectedId((id) => (id && annIds.has(id) ? id : null));
    setSelectedIds((ids) => ids.filter((id) => annIds.has(id)));
  }, []);

  const undo = useCallback(() => {
    flushHistory();
    const step = histPastRef.current.pop();
    if (!step) return;
    histFutureRef.current = [step, ...histFutureRef.current].slice(0, 80);
    const restored = applyOwnStep({ annotations, sequence: editSequence }, step, 'undo');
    histPrevRef.current = restored; // pre-sync so restoring doesn't record a new entry
    setAnnotations(restored.annotations);
    setEditSequence(restored.sequence);
    setDragCrop(null);
    keepLiveSelection(restored);
  }, [annotations, editSequence, flushHistory, keepLiveSelection]);

  const redo = useCallback(() => {
    flushHistory();
    const step = histFutureRef.current.shift();
    if (!step) return;
    histPastRef.current = [...histPastRef.current.slice(-79), step];
    const restored = applyOwnStep({ annotations, sequence: editSequence }, step, 'redo');
    histPrevRef.current = restored;
    setAnnotations(restored.annotations);
    setEditSequence(restored.sequence);
    setDragCrop(null);
    keepLiveSelection(restored);
  }, [annotations, editSequence, flushHistory, keepLiveSelection]);

  // ── キーで編集（2026-11-25 本人「Premiere や DaVinci の基本の編集機能を一通り」）──
  const selectedClipIdList = useCallback(() => (
    selectedSequenceClipIds.length > 0 ? selectedSequenceClipIds : selectedSequenceClipId ? [selectedSequenceClipId] : []
  ), [selectedSequenceClipId, selectedSequenceClipIds]);

  // Alt+←/→: 選んだクリップを1コマ（Shift で10コマ）動かす。隣のクリップに当たったらそこで止まる（消さない）
  // 引きずって1コマ動かしたのと同じ: 隣に重なるなら空いている段へ逃げる（Ctrl/⌘ も押せば上書き）
  const nudgeSelected = useCallback((frames: number, overwrite = false) => {
    if (!editSequence) return;
    const sel = selectedClipIdList().filter((id) => !isLockedClip(id));
    if (!sel.length) return;
    let ids = linkAV ? withPartners(editSequence, sel) : sel;
    if (linkAV) ids = [...ids, ...riderIds(editSequence, ids, clipLanes, mainLayer)];
    const set = new Set(ids);
    const cs = allSequenceClips.filter((c) => set.has(c.id));
    if (!cs.length) return;
    const d = Math.max(frames / fps, -Math.min(...cs.map((c) => c.timeline_start)));
    if (Math.abs(d) < 1e-6) return;
    const r = (v: number) => Number(v.toFixed(3));
    const moved = new Map<string, Partial<SequenceClip>>();
    for (const c of cs) moved.set(c.id, { timeline_start: r(c.timeline_start + d), timeline_end: r(c.timeline_end + d) });
    const map = moved as unknown as Map<string, Record<string, unknown>>;
    const placed = overwrite ? map : resolveFree(editSequence, map, clipLanes, { locked: lockedLanes, extra: annPlacements });
    setEditSequence(retimeCaptionCuts(editSequence, overwriteMoved(editSequence, placed, clipLanes) as EditSequence));
  }, [editSequence, selectedClipIdList, isLockedClip, linkAV, clipLanes, mainLayer, fps, annPlacements, allSequenceClips, lockedLanes]);

  // Alt+↑/↓: 選んだクリップを1つ上・下の段へ（空いている段まで。一番上より上は新しい段）
  const moveSelectedLanes = useCallback((up: boolean) => {
    if (!editSequence) return;
    const sel = selectedClipIdList().filter((id) => !isLockedClip(id));
    if (!sel.length) return;
    const set = new Set(sel);
    const obst: Placement[] = [...annPlacements];
    for (const c of allSequenceClips) {
      if (set.has(c.id)) continue;
      const l = clipLanes.get(String(c.id));
      if (l) obst.push({ id: c.id, zone: l.zone, layer: l.layer, start: c.timeline_start, end: c.timeline_end });
    }
    const moved = new Map<string, Partial<SequenceClip>>();
    for (const c of allSequenceClips) {
      if (!set.has(c.id)) continue;
      const l = clipLanes.get(String(c.id));
      if (!l) continue;
      const step = l.zone === 'visual' ? (up ? 1 : -1) : (up ? -1 : 1);
      const busy = (L: number) => lockedLanes.has(`${l.zone}-${L}`) || obst.some((o) => o.zone === l.zone && o.layer === L && o.end > c.timeline_start + 0.01 && o.start < c.timeline_end - 0.01);
      let L = l.layer + step;
      let guard = 0;
      while (L >= 0 && busy(L) && guard++ < 100) L += step;
      if (L < 0) continue;
      moved.set(c.id, { layer: L });
      obst.push({ id: c.id, zone: l.zone, layer: L, start: c.timeline_start, end: c.timeline_end });
    }
    if (!moved.size) { toast.message('その向きに空いている段がありません'); return; }
    setEditSequence(retimeCaptionCuts(editSequence, overwriteMoved(editSequence, moved as unknown as Map<string, Record<string, unknown>>, clipLanes) as EditSequence));
  }, [editSequence, selectedClipIdList, isLockedClip, allSequenceClips, clipLanes, annPlacements, lockedLanes]);

  // ↑/↓: 前・次のつなぎ目（クリップの頭と終わり）へ
  const jumpEditPoint = useCallback((dir: 1 | -1) => {
    const pts = editPoints(editSequence || {});
    const t = liveTimeRef.current;
    const next = dir > 0 ? pts.find((p) => p > t + 1e-3) : [...pts].reverse().find((p) => p < t - 1e-3);
    if (next === undefined) return;
    setPlaying(false);
    seekTimeline(next);
  }, [editSequence, seekTimeline]);

  // A: 赤線から後ろのクリップを全部の段で選ぶ／Shift+A: 赤線より前を選ぶ／Ctrl+A: 全部
  const selectByPlayhead = useCallback((which: 'after' | 'before' | 'all') => {
    const t = liveTimeRef.current;
    const ids = allSequenceClips.filter((c) => !isLockedClip(c.id) && (
      which === 'all' ? true : which === 'after' ? c.timeline_start >= t - 0.01 : c.timeline_end <= t + 0.01
    )).map((c) => c.id);
    setSelectedId(null);
    setSelectedIds([]);
    setSelectedSequenceClipIds(ids);
    setSelectedSequenceClipId(ids.length ? ids[ids.length - 1] : null);
    if (!ids.length) toast.message('選べるクリップがありません');
  }, [allSequenceClips, isLockedClip]);

  // Ctrl+L: 選んだクリップの映像と音声をつなぐ・つなぎを外す（Premiere と同じ）
  const toggleLinkSelected = useCallback(() => {
    const sel = new Set(selectedClipIdList());
    if (!sel.size || !editSequence) return;
    const chosen = allSequenceClips.filter((c) => sel.has(c.id));
    const links = new Set(chosen.map((c) => c.link_id).filter((x): x is string => !!x));
    if (links.size) {
      setEditSequence((cur) => cur && ({ ...cur, tracks: (cur.tracks || []).map((t) => ({ ...t, clips: (t.clips || []).map((c) => (c.link_id && links.has(c.link_id) ? { ...c, link_id: null } : c)) })) }));
      toast.message('つなぎを外しました（映像と音声を別々に動かせます）');
    } else if (chosen.length >= 2) {
      const id = `lk_${makeId()}`;
      setEditSequence((cur) => cur && ({ ...cur, tracks: (cur.tracks || []).map((t) => ({ ...t, clips: (t.clips || []).map((c) => (sel.has(c.id) ? { ...c, link_id: id } : c)) })) }));
      toast.message('つなぎました（一緒に動きます）');
    } else {
      toast.message('つなぐには2つ以上のクリップを選んでください');
    }
  }, [selectedClipIdList, editSequence, allSequenceClips]);

  // キーボードは最後に押した所に効かせる（2026-11-13 本人）: チャットの入力欄に文字を打った後に
  // タイムラインやプレビューを押したら、入力欄から外してエディターで受ける。タイムラインの部品は
  // 押した時に既定の動きを止めている（引きずりのため）ので、ブラウザが自分では入力欄から外さなかった。
  // 逆に入力欄を押せば入力欄に移るのはブラウザのまま。
  const editorRootRef = useRef<HTMLDivElement | null>(null);
  useEffect(() => {
    if (new URLSearchParams(window.location.search).get('keyfix') === '0') return; // 比べる時だけ前の作り
    const TEXT = 'input, textarea, select, [contenteditable]:not([contenteditable="false"])';
    const onDown = (event: PointerEvent) => {
      const root = editorRootRef.current;
      const target = event.target as HTMLElement | null;
      if (!root || !target || !root.contains(target)) return;
      if (target.closest(TEXT)) return;
      const active = document.activeElement as HTMLElement | null;
      if (active && active !== root && active.closest?.(TEXT)) active.blur();
      if (!target.closest('button, a[href], [tabindex]:not([tabindex="-1"])') && document.activeElement !== root) {
        root.focus({ preventScroll: true });
      }
    };
    window.addEventListener('pointerdown', onDown, true);
    return () => window.removeEventListener('pointerdown', onDown, true);
  }, []);

  useEffect(() => {
    const handleKeyDown = (event: KeyboardEvent) => {
      const target = event.target as HTMLElement | null;
      // Don't steal keys while typing, but DO allow Space/Delete/arrows when a button
      // has focus (e.g. right after clicking Play or a tool) — Space/etc. handlers
      // below call preventDefault so the focused button isn't also triggered.
      const modKey = event.ctrlKey || event.metaKey;
      const undoKey = modKey && !event.altKey && (event.key.toLowerCase() === 'z' || event.key.toLowerCase() === 'y');
      // Value controls (sliders, number boxes, selects, checkboxes) write straight into the timeline, so
      // Ctrl/Cmd+Z there is the editor's undo, not the box's own text undo (11/17 本人: 位置・サイズを
      // 直して Ctrl+Z が効かなかった). Text boxes (clip name, caption text, chat) keep their own undo.
      if (undoKey && isValueControl(target) && editorRootRef.current?.contains(target)) {
        (target as HTMLElement).blur();
      } else if (target?.closest('input, textarea, select, [contenteditable]:not([contenteditable="false"])')) return;
      // チャットの動画を大きく開いている間・動画そのものを操作している時は、キーはその動画のもの
      // （2026-11-27 本人「チャットで開いた動画をスペースで止めるとタイムラインが再生停止になる」）
      if (target?.closest('video, audio, [data-media-viewer]') || document.querySelector('[data-media-viewer]')) return;
      if (modKey && event.key.toLowerCase() === 'z') {
        event.preventDefault();
        if (event.shiftKey) redo();
        else undo();
        return;
      }
      if (modKey && event.key.toLowerCase() === 'y') {
        event.preventDefault();
        redo();
        return;
      }
      if (event.code === 'Space') {
        event.preventDefault();
        setPlayRate(1);
        setPlaying((p) => !p);
        return;
      }
      // L: 倍速で再生（押すたびに 2倍→3倍→4倍）。K: 止める（Premiere と同じ）
      if (!modKey && !event.altKey && (event.key === 'l' || event.key === 'L')) {
        event.preventDefault();
        const now = playingNowRef.current;
        setPlayRate((r) => (now && r >= 2 ? Math.min(4, r + 1) : 2));
        setPlaying(true);
        return;
      }
      if (!modKey && !event.altKey && (event.key === 'k' || event.key === 'K')) {
        event.preventDefault();
        setPlaying(false);
        return;
      }
      // P: プレビューを全画面に／戻す（前のエディターと同じ。Esc でも戻る）
      if (!modKey && !event.altKey && (event.key === 'p' || event.key === 'P')) {
        event.preventDefault();
        togglePreviewFullscreen();
        return;
      }
      // Home / End: 先頭・最後へ
      if (event.key === 'Home' || event.key === 'End') {
        event.preventDefault();
        seekTimeline(event.key === 'Home' ? 0 : contentDuration || 0);
        return;
      }
      // + / -: 再生位置を中心に拡大・縮小
      if (!modKey && (event.key === '+' || event.key === '=' || event.key === '-' || event.key === '_')) {
        event.preventDefault();
        const dir = event.key === '-' || event.key === '_' ? -1 : 1;
        requestZoom((value) => zoomStep(value * (dir > 0 ? 1.25 : 0.8), maxTimelineZoom));
        return;
      }
      if (event.key === 'Delete' || event.key === 'Backspace') {
        event.preventDefault();
        // 詰める（リップル）が ON の時、メインのクリップは Delete だけでも詰めて消す（Final Cut・DaVinci のカットと同じ）
        const selIds = selectedSequenceClipIds.length > 0 ? selectedSequenceClipIds : selectedSequenceClipId ? [selectedSequenceClipId] : [];
        const hasMain = rippleOn && mainLayer !== null && selIds.some((id) => { const l = clipLanes.get(String(id)); return l?.zone === 'visual' && l.layer === mainLayer; });
        if (event.shiftKey || hasMain) rippleDelete(); // close the gap
        else deleteSelected();              // leave a gap
        return;
      }
      // Q / W: 赤線の所のメインのクリップを、頭から赤線まで・赤線から終わりまで切って詰める（Premiere と同じ）
      if (!modKey && !event.altKey && (event.key === 'q' || event.key === 'Q' || event.key === 'w' || event.key === 'W')) {
        event.preventDefault();
        rippleTrimToPlayhead(event.key.toLowerCase() === 'q' ? 'start' : 'end');
        return;
      }
      // 道具: V 選択／C 切る／N ロール／Y スリップ／U スライド。Esc で選択へ戻す
      if (!modKey && !event.altKey && !event.shiftKey) {
        const k = event.key.toLowerCase();
        const toolOf: Record<string, 'select' | 'razor' | 'roll' | 'slip' | 'slide'> = { v: 'select', c: 'razor', n: 'roll', y: 'slip', u: 'slide' };
        if (toolOf[k]) { event.preventDefault(); setTimelineTool(toolOf[k]); return; }
      }
      if (event.key === 'Escape' && timelineToolRef.current !== 'select') { setTimelineTool('select'); return; }
      // A: 赤線から後ろを全部選ぶ（Shift+A は前）／Ctrl+A: 全部
      if (!event.altKey && event.key.toLowerCase() === 'a') {
        event.preventDefault();
        selectByPlayhead(modKey ? 'all' : event.shiftKey ? 'before' : 'after');
        return;
      }
      if (modKey && !event.altKey && event.key.toLowerCase() === 'l') { event.preventDefault(); toggleLinkSelected(); return; }
      // \: 全体が見える大きさへ
      if (!modKey && event.key === '\\') { event.preventDefault(); requestZoom(1); return; }
      // ↑/↓: 前・次のつなぎ目へ。Alt+↑/↓: 選んだクリップを上・下の段へ
      if (event.key === 'ArrowUp' || event.key === 'ArrowDown') {
        event.preventDefault();
        if (event.altKey) moveSelectedLanes(event.key === 'ArrowUp');
        else jumpEditPoint(event.key === 'ArrowDown' ? 1 : -1);
        return;
      }
      // Alt+←/→: 選んだクリップを1コマ（Shift で10コマ）動かす
      if (event.altKey && (event.key === 'ArrowLeft' || event.key === 'ArrowRight')) {
        event.preventDefault();
        nudgeSelected((event.key === 'ArrowRight' ? 1 : -1) * (event.shiftKey ? 10 : 1), modKey);
        return;
      }
      // Cut at the playhead — S (Premiere C/B style) or Ctrl/Cmd+B.
      if ((!modKey && (event.key === 's' || event.key === 'S')) || (modKey && event.key.toLowerCase() === 'b')) {
        event.preventDefault();
        splitAtPlayhead();
        return;
      }
      if (event.key === 'ArrowLeft' || event.key === 'ArrowRight') {
        event.preventDefault();
        setPlaying(false);
        const unit = (event.shiftKey ? 10 : 1) / fps;
        const direction = event.key === 'ArrowRight' ? 1 : -1;
        const nextTime = Number(clamp(liveTimeRef.current + direction * unit, 0, timelineDuration || duration || 0).toFixed(3));
        seekTimeline(nextTime);
      }
    };
    // Space は再生/停止だけにする。Chrome はボタンを押した後にそのボタンに残った Space を、離した時（keyup）に
    // もう一度押したことにする（keydown を止めても）。効果音の＋を押してから Space で再生すると、同じ効果音が
    // もう1つ入っていた（2026-11-18 本人「効果音を1回追加すると2つ入る」）。どのボタンでも同じなので、ここで止める。
    const handleKeyUp = (event: KeyboardEvent) => {
      if (event.code !== 'Space') return;
      const target = event.target as HTMLElement | null;
      if (target?.closest('input, textarea, select, [contenteditable]:not([contenteditable="false"])')) return;
      if (target?.closest('video, audio, [data-media-viewer]') || document.querySelector('[data-media-viewer]')) return;
      if (target?.closest('button, [role="button"], summary, a[href]')) event.preventDefault();
    };
    window.addEventListener('keydown', handleKeyDown);
    window.addEventListener('keyup', handleKeyUp);
    return () => { window.removeEventListener('keydown', handleKeyDown); window.removeEventListener('keyup', handleKeyUp); };
  }, [currentTime, deleteSelected, duration, fps, redo, rippleDelete, rippleTrimToPlayhead, rippleOn, mainLayer, clipLanes, selectedSequenceClipIds, selectedSequenceClipId, seekTimeline, splitAtPlayhead, timelineDuration, undo, togglePreviewFullscreen, contentDuration, maxTimelineZoom,
    selectByPlayhead, toggleLinkSelected, moveSelectedLanes, jumpEditPoint, nudgeSelected]);

  const markerPointRef = useRef<Point | null>(null);
  const handlePointerDown = useCallback(
    (event: React.PointerEvent) => {
      if (event.target === event.currentTarget) clearSelection();
      const point = getPoint(event);
      if (!point) return;
      setIsPointerDown(true);
      if (tool === 'select') return;
      // Starting a new drawing clears any in-progress draft/pending immediately (on the FIRST
      // click), so the old rectangle disappears the moment you start redrawing — not on release.
      setDraftRect(null);
      setDraftPath(null);
      setPendingAnnotation(null);
      setTypePicker(null);
      if (tool === 'rect') {
        setDraftRect({ start: point, end: point });
      } else if (tool === 'freehand') {
        setDraftPath([point]);
      } else if (tool === 'marker') {
        // A marker is a point note → always a "ダンに指示" pin (no type choice needed). 置くのは指を離した時:
        // 押した時に置くと、続く mouseup/click が言葉の欄から入力の先を奪い、そのまま打ち始められなかった
        markerPointRef.current = point;
      }
    },
    [clearSelection, getPoint, tool]
  );

  const handlePointerMove = useCallback(
    (event: React.PointerEvent) => {
      if (!isPointerDown) return;
      const point = getPoint(event);
      if (!point) return;
      if (draftRect) setDraftRect({ ...draftRect, end: point });
      if (draftPath) setDraftPath((prev) => (prev ? [...prev, point] : [point]));
    },
    [draftPath, draftRect, getPoint, isPointerDown]
  );

  const handlePointerUp = useCallback(() => {
    setIsPointerDown(false);
    if (markerPointRef.current) {
      const point = markerPointRef.current;
      markerPointRef.current = null;
      commitAnnotation({ kind: 'marker', label: 'comment', data: { point } }, 'comment', 1);
    }
    // On release we DON'T commit — we open a type picker at the shape so the user chooses
    // ぼかし / 生成 / ダンに指示. Drawing a shape no longer implies "ぼかし".
    if (draftRect) {
      const x = Math.min(draftRect.start.x, draftRect.end.x);
      const y = Math.min(draftRect.start.y, draftRect.end.y);
      const width = Math.abs(draftRect.end.x - draftRect.start.x);
      const height = Math.abs(draftRect.end.y - draftRect.start.y);
      if (width > 0.008 && height > 0.008) {
        setTypePicker({ kind: 'rect', data: { x, y, width, height }, cx: x + width / 2, cy: y + height / 2 });
      }
      setDraftRect(null);
    }
    if (draftPath) {
      // ペンは「ここをこうして」を描いて伝える道具。描き終えたらそのまま指示になり、右の欄で言葉を足して送る
      if (draftPath.length > 1) commitAnnotation({ kind: 'freehand', label: 'comment', data: { points: draftPath } }, 'comment', 1);
      setDraftPath(null);
    }
  }, [draftPath, draftRect, commitAnnotation]);

  const rectStyle = (data: Record<string, unknown>) => {
    const x = Number(data.x || 0);
    const y = Number(data.y || 0);
    const width = Number(data.width || 0);
    const height = Number(data.height || 0);
    return {
      left: `${x * 100}%`,
      top: `${y * 100}%`,
      width: `${width * 100}%`,
      height: `${height * 100}%`,
    };
  };

  const draftRectStyle = draftRect
    ? {
        left: `${Math.min(draftRect.start.x, draftRect.end.x) * 100}%`,
        top: `${Math.min(draftRect.start.y, draftRect.end.y) * 100}%`,
        width: `${Math.abs(draftRect.end.x - draftRect.start.x) * 100}%`,
        height: `${Math.abs(draftRect.end.y - draftRect.start.y) * 100}%`,
      }
    : null;

  const laneLabelColRef = useRef<HTMLDivElement | null>(null);
  useEffect(() => {
    const sc = timelineScrollRef.current;
    const col = laneLabelColRef.current;
    if (!sc || !col) return;
    const place = () => { col.style.transform = sc.scrollLeft ? `translateX(${sc.scrollLeft}px)` : ''; };
    place();
    sc.addEventListener('scroll', place, { passive: true });
    return () => sc.removeEventListener('scroll', place);
  });

  const timelineTrackStyle = useMemo(
    () => ({
      width: `${timelineZoom * 100}%`,
      minWidth: '100%',
    }),
    [timelineZoom]
  );


  const updateAnnotationTime = useCallback(
    (id: string, start: number, end: number, layer?: number) => {
      const maxDuration = duration || Math.max(end, start + 0.1);
      const nextStart = Number(clamp(start, 0, maxDuration).toFixed(2));
      const nextEnd = Number(clamp(end, nextStart + 0.1, maxDuration).toFixed(2));
      setAnnotations((prev) => prev.map((a) => (a.id === id
        ? { ...a, start: nextStart, end: nextEnd, ...(typeof layer === 'number' ? { data: { ...(a.data as object), layer } } : {}) }
        : a)));
    },
    [duration]
  );

  useEffect(() => {
    if (!timelineDrag) return;
    const moveDrag = (event: PointerEvent) => {
      if (!timelineDuration) return;
      const rect = timelineRef.current?.getBoundingClientRect();
      if (!rect) return;
      const delta = ((event.clientX - timelineDrag.startClientX + dragScrollDx()) / rect.width) * timelineDuration;
      const length = Math.max(0.1, timelineDrag.originalEnd - timelineDrag.originalStart);
      if (timelineDrag.mode === 'move') {
        const nextStart = clamp(timelineDrag.originalStart + delta, 0, Math.max(0, timelineDuration - length));
        // Vertical: dragging into another lane (same zone) changes the annotation's layer = up/down
        // lane move, like sequence clips. Frozen geometry + 8px deadband keep it from oscillating.
        let layer: number | undefined;
        const ann = annotations.find((a) => a.id === timelineDrag.id);
        if (ann) {
          const zone = trackForIntent(ann.intent);
          const yWithin = event.clientY - rect.top;
          const geom = dragLaneGeomRef.current || laneGeomRef.current;
          const cand = geom.find((g) => g.zone === zone && yWithin >= g.top + 8 && yWithin < g.bottom - 8);
          if (cand) layer = cand.layer;
        }
        updateAnnotationTime(timelineDrag.id, nextStart, nextStart + length, layer);
      } else if (timelineDrag.mode === 'start') {
        updateAnnotationTime(timelineDrag.id, timelineDrag.originalStart + delta, timelineDrag.originalEnd);
      } else {
        updateAnnotationTime(timelineDrag.id, timelineDrag.originalStart, timelineDrag.originalEnd + delta);
      }
    };
    const clearDrag = () => { setTimelineDrag(null); dragLaneGeomRef.current = null; };
    window.addEventListener('pointermove', moveDrag);
    window.addEventListener('pointerup', clearDrag);
    window.addEventListener('pointercancel', clearDrag);
    return () => {
      window.removeEventListener('pointermove', moveDrag);
      window.removeEventListener('pointerup', clearDrag);
      window.removeEventListener('pointercancel', clearDrag);
    };
  }, [timelineDuration, timelineDrag, updateAnnotationTime, annotations]);

  useEffect(() => {
    if (!pendingTimelineDrag || !pendingAnnotation) return;
    const moveDrag = (event: PointerEvent) => {
      if (!timelineDuration) return;
      const rect = timelineRef.current?.getBoundingClientRect();
      if (!rect) return;
      const delta = ((event.clientX - pendingTimelineDrag.startClientX + dragScrollDx()) / rect.width) * timelineDuration;
      const length = Math.max(0.1, pendingTimelineDrag.originalEnd - pendingTimelineDrag.originalStart);
      if (pendingTimelineDrag.mode === 'move') {
        const nextStart = clamp(pendingTimelineDrag.originalStart + delta, 0, Math.max(0, timelineDuration - length));
        updatePendingTime(nextStart, nextStart + length);
      } else if (pendingTimelineDrag.mode === 'start') {
        updatePendingTime(pendingTimelineDrag.originalStart + delta, pendingTimelineDrag.originalEnd);
      } else {
        updatePendingTime(pendingTimelineDrag.originalStart, pendingTimelineDrag.originalEnd + delta);
      }
    };
    const clearDrag = () => setPendingTimelineDrag(null);
    window.addEventListener('pointermove', moveDrag);
    window.addEventListener('pointerup', clearDrag);
    window.addEventListener('pointercancel', clearDrag);
    return () => {
      window.removeEventListener('pointermove', moveDrag);
      window.removeEventListener('pointerup', clearDrag);
      window.removeEventListener('pointercancel', clearDrag);
    };
  }, [pendingAnnotation, pendingTimelineDrag, timelineDuration, updatePendingTime]);

  // 再生位置をつかんで動かす。再生中につかんだら、つかんでいる間だけ止めて、離したらその位置から再生を続ける
  // （2026-11-13 本人「再生中でも普通に動かせるようにしたい」）。
  // つかんだまま枠の左右の端へ寄せると、指を止めていてもその向きへ流れ続ける（端からの距離で速くなる）。
  const scrubPointerXRef = useRef<number | null>(null);
  const resumeAfterScrubRef = useRef(false);
  const timeAtVisibleX = useCallback((clientX: number): number => {
    const sc = timelineScrollRef.current;
    const track = timelineRef.current;
    const td = timelineDurationRef.current;
    if (!track || !td) return 0;
    const sr = sc?.getBoundingClientRect();
    const tr = track.getBoundingClientRect();
    // 枠の外へ出たら、見えている端の位置にとどめる（赤線が画面の外へ飛ばない）
    const x = sr ? clamp(clientX, Math.max(sr.left, tr.left), Math.min(sr.right - 1, tr.right)) : clientX;
    return Number(clamp(((x - tr.left) / tr.width) * td, 0, td).toFixed(3));
  }, []);
  const beginScrub = useCallback((clientX: number) => {
    if (playingRef.current) {
      resumeAfterScrubRef.current = true;
      setPlaying(false);
    }
    scrubbingRef.current = true;
    scrubPointerXRef.current = clientX;
    seekTimeline(timeAtVisibleX(clientX));
    setIsTimelineScrubbing(true);
  }, [seekTimeline, timeAtVisibleX]);
  useEffect(() => {
    if (!isTimelineScrubbing) return;
    // つかんでいる間も、段やページ全体の見た目（手の形の印）は変えない。段ごとに印を付け外しすると、
    // 2,000個を超えるクリップの見た目を毎回計算し直して、押すたびに0.1秒以上止まっていた（2026-11-16）。
    let lastT = -1;
    const moveScrub = (event: PointerEvent) => {
      scrubPointerXRef.current = event.clientX;
      const t = timeAtVisibleX(event.clientX);
      if (t !== lastT) { lastT = t; seekTimeline(t); }
    };
    let raf = 0;
    const edgeLoop = () => {
      raf = requestAnimationFrame(edgeLoop);
      const x = scrubPointerXRef.current;
      const sc = timelineScrollRef.current;
      if (x == null || !sc || sc.scrollWidth <= sc.clientWidth) return;
      const r = sc.getBoundingClientRect();
      const ZONE = 36;
      let v = 0;
      if (x > r.right - ZONE) v = Math.min(80, 4 + (x - (r.right - ZONE)) * 0.6);
      else if (x < r.left + ZONE) v = -Math.min(80, 4 + (r.left + ZONE - x) * 0.6);
      if (!v) return;
      const before = sc.scrollLeft;
      sc.scrollLeft = clamp(before + v, 0, sc.scrollWidth - sc.clientWidth);
      if (sc.scrollLeft === before) return;
      const t = timeAtVisibleX(x);
      if (t !== lastT) { lastT = t; seekTimeline(t); }
    };
    raf = requestAnimationFrame(edgeLoop);
    const stopScrub = () => {
      scrubbingRef.current = false;
      scrubPointerXRef.current = null;
      setIsTimelineScrubbing(false);
      if (resumeAfterScrubRef.current) {
        resumeAfterScrubRef.current = false;
        setPlaying(true);
      }
    };
    window.addEventListener('pointermove', moveScrub);
    window.addEventListener('pointerup', stopScrub);
    window.addEventListener('pointercancel', stopScrub);
    return () => {
      cancelAnimationFrame(raf);
      window.removeEventListener('pointermove', moveScrub);
      window.removeEventListener('pointerup', stopScrub);
      window.removeEventListener('pointercancel', stopScrub);
    };
  }, [isTimelineScrubbing, seekTimeline, timeAtVisibleX]);

  const handleTimelinePointerDown = useCallback(
    (event: React.PointerEvent<HTMLDivElement>) => {
      if (event.button !== 0) return; // right-drag is rubber-band select, not scrub
      event.preventDefault();
      clearSelection();
      beginScrub(event.clientX);
    },
    [clearSelection, beginScrub]
  );

  const handleTimelineWheel = useCallback((event: WheelEvent) => {
    // Shift+ホイール、またはトラックパッドのつまみ（ブラウザには Ctrl+ホイールとして届く）で拡大・縮小
    if (!event.shiftKey && !event.ctrlKey) return;
    event.preventDefault();
    const factor = event.ctrlKey && !event.shiftKey
      ? Math.exp(clamp(-event.deltaY, -50, 50) * 0.01)
      : (event.deltaY > 0 ? 1 / 1.2 : 1.2);
    requestZoom((value) => zoomStep(value * factor, maxTimelineZoom));
  }, [timelineDuration, maxTimelineZoom]);
  // React の onWheel は受け身の受け手で、既定の動き（Ctrl+ホイールでページ全体の拡大）を止められない。
  // タイムラインの上では止めたいので、止められる受け手を直に付ける。
  useEffect(() => {
    const el = timelineScrollRef.current;
    if (!el) return;
    el.addEventListener('wheel', handleTimelineWheel, { passive: false });
    return () => el.removeEventListener('wheel', handleTimelineWheel);
  }, [handleTimelineWheel]);

  // Edge-scroll on playhead MOVEMENT: only scroll when the playhead reaches the viewport edge —
  // staying put for fine adjustments in the middle (centering on every move made the whole timeline
  // shift under the cursor and was impossible to scrub precisely).
  useEffect(() => {
    const scroller = timelineScrollRef.current;
    const track = timelineRef.current;
    if (!scroller || !track || !timelineDuration) return;
    if (danReplayingRef.current) return; // Dan's replay pans the view itself
    if (playing || isTimelineScrubbing) return; // 再生中は followPlayhead、つかんでいる間は端の自動送りが受け持つ
    const playX = track.offsetLeft + (currentTime / timelineDuration) * track.offsetWidth;
    const margin = 40;
    const left = scroller.scrollLeft;
    const right = left + scroller.clientWidth;
    if (playX < left + margin) scroller.scrollLeft = Math.max(0, playX - margin);
    else if (playX > right - margin) scroller.scrollLeft = playX - scroller.clientWidth + margin;
  }, [currentTime, timelineDuration, playing, isTimelineScrubbing]);

  // 赤線の位置合わせ: 止まっている時は currentTime、再生中は毎コマの値。タイムラインの幅は覚えておき、毎コマ測らない。
  useLayoutEffect(() => {
    if (timelineRef.current) trackWidthRef.current = timelineRef.current.offsetWidth;
    placePlayhead(liveTimeRef.current);
  }, [timelineDuration, timelineZoom, placePlayhead]);
  const wasPlayingRef = useRef(false);
  useLayoutEffect(() => {
    if (playing) { wasPlayingRef.current = true; return; }
    if (wasPlayingRef.current) {
      // 止めた瞬間: 8回/秒の値は少し古いので、毎コマの最新の位置で止める
      wasPlayingRef.current = false;
      if (timeFlushRef.current != null) { window.clearTimeout(timeFlushRef.current); timeFlushRef.current = null; }
      if (Math.abs(liveTimeRef.current - currentTime) > 0.0005) { setCurrentTime(liveTimeRef.current); return; }
    }
    liveTimeRef.current = currentTime;
    placePlayhead(currentTime);
    if (timeReadoutRef.current) timeReadoutRef.current.textContent = fmtTime(currentTime);
  }, [currentTime, playing, placePlayhead]);
  useEffect(() => {
    const track = timelineRef.current;
    if (!track) return;
    const ro = new ResizeObserver(() => {
      trackWidthRef.current = track.offsetWidth;
      placePlayhead(liveTimeRef.current);
    });
    trackWidthRef.current = track.offsetWidth;
    ro.observe(track);
    return () => ro.disconnect();
  }, [placePlayhead]);

  // On ZOOM, centre the playhead (zoom is an explicit action that zooms AROUND the red line).
  useEffect(() => {
    const scroller = timelineScrollRef.current;
    const track = timelineRef.current;
    if (!scroller || !track || !timelineDuration) return;
    const redlineX = (liveTimeRef.current / timelineDuration) * track.offsetWidth;
    scroller.scrollLeft = track.offsetLeft + redlineX - scroller.clientWidth / 2;
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [timelineZoom]);

  // 拡大率を変える入口（つまみ・Shift+ホイール・＋／－）。変えている間はクリップを描き直さず、
  // タイムラインを横に引き伸ばして見せる（遅いPCで1段ごとに0.25〜0.6秒止まっていた。2026-11-16）。
  // 止めて0.25秒たつ・つまみを離す・2倍を超えて引き伸ばした時に、本当の拡大率で描き直す。
  timelineZoomRef.current = timelineZoom;
  const zoomCommitTimerRef = useRef<number | null>(null);
  const showZoom = useCallback((target: number) => {
    const track = timelineRef.current;
    const scroller = timelineScrollRef.current;
    const committed = timelineZoomRef.current;
    const k = target / committed;
    zoomScaleRef.current = k;
    if (track) {
      track.style.transformOrigin = '0 0';
      track.style.transform = k === 1 ? '' : `scaleX(${k})`;
      // 引き伸ばしている間は、今の絵をそのまま伸ばして見せる（伸ばすたびに描き直すと、Windows では
      // つまみを動かす1回ごとに画面の塗り直しが重なって固まっていた。2026-11-19）
      track.style.willChange = k === 1 ? '' : 'transform';
    }
    zoomPreview.set(target === committed ? null : target);
    placePlayhead(liveTimeRef.current);
    // 赤線を中心に拡大・縮小する（本当の拡大率に切り替えた時と同じ位置）
    const center = () => {
      const td = timelineDurationRef.current;
      if (!scroller || !track || !td) return;
      const w = track.offsetWidth * zoomScaleRef.current;
      scroller.scrollLeft = track.offsetLeft + (liveTimeRef.current / td) * w - scroller.clientWidth / 2;
    };
    center();
    window.requestAnimationFrame(center);
  }, [zoomPreview, placePlayhead]);
  const commitZoom = useCallback(() => {
    if (zoomCommitTimerRef.current != null) { window.clearTimeout(zoomCommitTimerRef.current); zoomCommitTimerRef.current = null; }
    const target = zoomPreview.get();
    if (target != null && target !== timelineZoomRef.current) setTimelineZoom(target);
  }, [zoomPreview]);
  const requestZoom = useCallback((next: number | ((current: number) => number), now = false) => {
    const current = zoomPreview.get() ?? timelineZoomRef.current;
    const target = typeof next === 'function' ? next(current) : next;
    if (target === current) { if (now) commitZoom(); return; }
    showZoom(target);
    const k = target / timelineZoomRef.current;
    if (now || k > 2 || k < 0.5) { commitZoom(); return; }
    if (zoomCommitTimerRef.current != null) window.clearTimeout(zoomCommitTimerRef.current);
    zoomCommitTimerRef.current = window.setTimeout(commitZoom, 250);
  }, [zoomPreview, showZoom, commitZoom]);
  // 本当の拡大率に切り替わった瞬間（描き直しと同じコマ）に引き伸ばしを外す。その間にさらに動いていれば、残りの分だけ引き伸ばす
  useLayoutEffect(() => {
    const pending = zoomPreview.get();
    if (pending != null && pending !== timelineZoom) { showZoom(pending); return; }
    zoomScaleRef.current = 1;
    if (timelineRef.current) { timelineRef.current.style.transform = ''; timelineRef.current.style.willChange = ''; }
    zoomPreview.set(null);
    placePlayhead(liveTimeRef.current);
  }, [timelineZoom, zoomPreview, showZoom, placePlayhead]);
  useEffect(() => () => { if (zoomCommitTimerRef.current != null) window.clearTimeout(zoomCommitTimerRef.current); }, []);

  const startTimelineDrag = useCallback(
    (event: React.PointerEvent, annotation: ReviewAnnotation, mode: TimelineDrag['mode']) => {
      event.preventDefault();
      event.stopPropagation();
      selectAnnotation(annotation.id, event.shiftKey || event.ctrlKey || event.metaKey);
      // Freeze lane geometry for stable vertical hit-testing (no reflow oscillation while dragging).
      dragLaneGeomRef.current = laneGeomRef.current.map((g) => ({ ...g }));
      setTimelineDrag({
        id: annotation.id,
        mode,
        startClientX: event.clientX,
        originalStart: annotation.start,
        originalEnd: annotation.end ?? annotation.start + 0.5,
      });
      try {
        (event.currentTarget as HTMLElement).setPointerCapture(event.pointerId);
      } catch {
        /* ignore */
      }
    },
    [selectAnnotation]
  );

  const startPendingTimelineDrag = useCallback(
    (event: React.PointerEvent, mode: PendingTimelineDrag['mode']) => {
      if (!pendingAnnotation) return;
      event.preventDefault();
      event.stopPropagation();
      setPendingTimelineDrag({
        mode,
        startClientX: event.clientX,
        originalStart: pendingAnnotation.start,
        originalEnd: pendingAnnotation.end ?? pendingAnnotation.start + 0.5,
      });
      try {
        (event.currentTarget as HTMLElement).setPointerCapture(event.pointerId);
      } catch {
        /* ignore */
      }
    },
    [pendingAnnotation]
  );

  const updateSequenceClips = useCallback((clipIds: Set<string>, patch: Partial<SequenceClip> | ((clip: SequenceClip) => Partial<SequenceClip>)) => {
    if (clipIds.size === 0) return;
    setEditSequence((current) => {
      if (!current) return current;
      const tracks = (current.tracks || []).map((track) => ({
        ...track,
        clips: (track.clips || []).map((clip) => (clipIds.has(String(clip.id)) ? { ...clip, ...(typeof patch === 'function' ? patch(clip) : patch) } : clip)),
      }));
      const nextDuration = Math.max(0, ...tracks.flatMap((track) => (track.clips || []).map((clip) => clip.timeline_end || 0)));
      return { ...current, duration: Number(nextDuration.toFixed(3)), tracks };
    });
  }, [nativeShell, nativeSend]);

  const updateSequenceClip = useCallback((clipId: string, patch: Partial<SequenceClip>) => {
    updateSequenceClips(new Set([clipId]), patch);
  }, [updateSequenceClips]);

  // Edits from the side panel apply to ALL selected clips (absolute values), so resize /
  // crop / position / volume can be set on many clips at once.
  const updateSelectedSequenceClip = useCallback((patch: Partial<SequenceClip>) => {
    const ids = new Set(selectedSequenceClipIds.length > 0 ? selectedSequenceClipIds : selectedSequenceClipId ? [selectedSequenceClipId] : []);
    updateSequenceClips(ids, patch);
  }, [selectedSequenceClipId, selectedSequenceClipIds, updateSequenceClips]);

  useEffect(() => {
    if (!inlineCaption && !activeWords) return;
    const outside = (event: PointerEvent) => {
      if ((event.target as Element)?.closest('[data-clip-inspector], [contenteditable]')) return;
      setInlineCaption(null);
      setWordSelection(null);
    };
    document.addEventListener('pointerdown', outside, true);
    return () => document.removeEventListener('pointerdown', outside, true);
  }, [inlineCaption, activeWords]);

  const exitCaptionEdit = () => { setInlineCaption(null); setWordSelection(null); };
  function selectWords(field: HTMLTextAreaElement) {
    if (selectedSequenceClip && document.activeElement === field) setWordSelection({ id: selectedSequenceClip.id, s: field.selectionStart, e: field.selectionEnd });
  }

  function editCaptionText(value: string) {
    if (!selectedSequenceClip) return;
    const style = selectedSequenceClip.style;
    if (style?.colorSpans?.length && selectedSequenceClipIds.length <= 1) {
      updateSequenceClip(selectedSequenceClip.id, { text: value, style: { ...style,
        colorSpans: moveWordStyles(style.colorSpans, selectedSequenceClip.text || '', value) } });
    } else updateSelectedSequenceClip({ text: value });
  }

  function setCaptionLetters(patch: WordLook, whole: Partial<CaptionStyle> = patch) {
    if (!selectedSequenceClip) return;
    if (activeWords) {
      updateSequenceClips(new Set([selectedSequenceClip.id]), clip => ({
        style: { ...clip.style, colorSpans: styleWords(clip.style?.colorSpans, activeWords, patch) },
      }));
      return;
    }
    // Keep unrelated emphasis and each selected caption's own base design.
    const ids = new Set(selectedSequenceClipIds.length ? selectedSequenceClipIds : [selectedSequenceClip.id]);
    const cleared = Object.fromEntries(Object.keys(patch).map(key => [key, undefined]));
    updateSequenceClips(ids, clip => {
      const style = clip.style || {};
      return { style: { ...style, ...whole,
        ...(style.colorSpans?.length ? { colorSpans: styleWords(style.colorSpans, { s: 0, e: clip.text?.length ?? 0 }, cleared) } : {}),
      } };
    });
  }
  const selectedWordLook = activeWords ? [...(selectedSequenceClip?.style?.colorSpans || [])].reverse()
    .find(span => span.s <= activeWords.s && activeWords.s < span.e) : null;
  // --- pop-out effect preview: when 飛び出し is applied/changed, prepare a browser-playable
  // alpha overlay (matted person breaking out of the wipe box) once, so the editor preview can
  // show it without per-frame matting. Keyed by clip id; the SAME layer is used at export. ---
  type PopoutPrep = {
    url?: string; preparing?: boolean; progress?: number; key?: string; error?: string;
    pendingUrl?: string; pendingParams?: Record<string, unknown>;
  };
  const [popoutPreviews, setPopoutPreviews] = useState<Record<string, PopoutPrep>>({});
  const currentFormat = editSequence?.format || initialSequence?.format || '9:16';
  // Merge params into a clip's popout effect via the LATEST sequence state (the clip object a
  // bake started from may be stale by the time it finishes — e.g. it was split meanwhile).
  // The bake canvas extends beyond the frame by `margins` (so off-screen card parts / the head /
  // the shadow keep real pixels instead of a hard cut) — when the margins change vs what the
  // clip's display position was composed for, re-express the position so nothing moves on screen.
  type PopoutMargins = { l: number; t: number; r: number; b: number };
  const mergePopoutParams = useCallback((clipId: string, params: Record<string, unknown>, margins?: PopoutMargins) => {
    setEditSequence((current) => {
      if (!current) return current;
      const tracks = (current.tracks || []).map((track) => ({
        ...track,
        clips: (track.clips || []).map((c) => {
          if (String(c.id) !== clipId) return c;
          const effects = (c.effects || []).map((e) =>
            e.type === 'popout'
              ? { ...e, params: { ...(e.params || {}), ...params, ...(margins ? { margins } : {}) } }
              : e);
          let position = c.position;
          if (margins) {
            const oldM = ((c.effects || []).find((e) => e.type === 'popout')?.params?.margins || {}) as Partial<PopoutMargins>;
            const o = { l: Number(oldM.l || 0), t: Number(oldM.t || 0), r: Number(oldM.r || 0), b: Number(oldM.b || 0) };
            if (o.l !== margins.l || o.t !== margins.t || o.r !== margins.r || o.b !== margins.b) {
              const p = position || { x: 0, y: 0, width: 1, height: 1 };
              // undo the OLD margins' compose to recover the base-frame rect, then apply the new
              const bw = p.width / (1 + o.l + o.r);
              const bh = p.height / (1 + o.t + o.b);
              const bx = p.x + bw * o.l;
              const by = p.y + bh * o.t;
              position = {
                x: Number((bx - bw * margins.l).toFixed(4)),
                y: Number((by - bh * margins.t).toFixed(4)),
                width: Number((bw * (1 + margins.l + margins.r)).toFixed(4)),
                height: Number((bh * (1 + margins.t + margins.b)).toFixed(4)),
              };
            }
          }
          return { ...c, effects, ...(position !== c.position ? { position } : {}) };
        }),
      }));
      return { ...current, tracks };
    });
  }, []);
  const preparePopout = useCallback(async (clip: SequenceClip | null) => {
    if (!clip) return;
    const eff = (clip.effects || []).find((e) => e.type === 'popout');
    if (!eff) { setPopoutPreviews((m) => { const n = { ...m }; delete n[clip.id]; return n; }); return; }
    if (!roomId || !clip.asset_id) return;  // preview needs room-based source; export still works
    // Bake from the effect's CARD BOX (params.box), not the clip's display position — the display
    // position is the user's free move/scale and must not drive re-generation. Look params are a
    // fixed template (no live knobs); stored values are honored for backward compat.
    const box = popoutBox(clip);
    const intensity = (eff.params?.intensity as string) || 'mid';
    const shadow = (eff.params?.shadow as boolean | undefined) ?? true;
    setPopoutPreviews((m) => ({ ...m, [clip.id]: { ...m[clip.id], preparing: true, progress: 0, error: undefined } }));
    try {
      const res = await fetch('/api/v1/production-assets/popout-overlay', {
        method: 'POST', headers: { 'Content-Type': 'application/json' }, credentials: 'include',
        body: JSON.stringify({ room_id: roomId, asset_id: clip.asset_id, position: box,
          source_start: clip.source_start, source_end: clip.source_end, format: currentFormat, intensity, shadow }),
      });
      if (!res.ok) throw new Error(String(res.status));
      const data = await res.json();
      // What gets persisted on the effect once the bake is READY: the cache key + the padded
      // bake window (trims inside it never re-bake; the native inpoint is relative to it).
      const baked = {
        overlay_key: String(data.key || ''), bake_start: Number(data.bake_start),
        bake_end: Number(data.bake_end), baked_format: currentFormat, box,
        bake_v: Number(data.bake_v || 0),
      };
      if (data.ready) {
        setPopoutPreviews((m) => ({ ...m, [clip.id]: { url: String(data.url || ''), preparing: false, progress: 100, key: baked.overlay_key } }));
        mergePopoutParams(String(clip.id), baked, asPopoutMargins(data.margins));
      } else {
        setPopoutPreviews((m) => ({ ...m, [clip.id]: {
          ...m[clip.id], preparing: true, progress: Number(data.progress || 0),
          key: baked.overlay_key, pendingUrl: String(data.url || ''), pendingParams: baked,
        } }));
      }
    } catch {
      setPopoutPreviews((m) => ({ ...m, [clip.id]: { preparing: false, error: '生成に失敗しました' } }));
    }
  }, [roomId, currentFormat, mergePopoutParams]);

  // Poll the bake progress for every in-flight clip (the server writes 0→100 as frames are
  // matted) and finalize: store the overlay URL for the preview + persist the key/bake window
  // on the clip so the native engine and the export pick the SAME cached file.
  useEffect(() => {
    const waiting = Object.entries(popoutPreviews).filter(([, v]) => v?.preparing && v.key);
    if (!waiting.length || !roomId) return;
    let cancelled = false;
    const tick = async () => {
      for (const [clipId, st] of waiting) {
        try {
          const res = await fetch(
            `/api/v1/production-assets/popout-overlay/status?room_id=${encodeURIComponent(roomId)}&key=${encodeURIComponent(st.key || '')}`,
            { credentials: 'include' });
          if (!res.ok) continue;
          const d = await res.json();
          if (cancelled) return;
          if (d.ready) {
            setPopoutPreviews((m) => ({ ...m, [clipId]: { url: st.pendingUrl, preparing: false, progress: 100, key: st.key } }));
            if (st.pendingParams) mergePopoutParams(clipId, st.pendingParams, asPopoutMargins(d.margins));
          } else if (d.error) {
            setPopoutPreviews((m) => ({ ...m, [clipId]: { preparing: false, error: String(d.error) } }));
          } else if (d.stale) {
            // the server restarted mid-bake — clear so the scheduler re-requests it
            setPopoutPreviews((m) => ({ ...m, [clipId]: {} }));
          } else {
            setPopoutPreviews((m) => ({ ...m, [clipId]: { ...m[clipId], progress: Number(d.progress || 0) } }));
          }
        } catch { /* transient network error — next tick retries */ }
      }
    };
    const t = window.setInterval(tick, 700);
    return () => { cancelled = true; window.clearInterval(t); };
  }, [popoutPreviews, roomId, mergePopoutParams]);

  // Auto-prepare overlays for clips that already carry the pop-out effect (loaded content / preset)
  // so the preview shows them without a manual re-apply. ONE AT A TIME — matting is heavy (4K),
  // firing all clips at once storms the GPU. Prioritize the clip under the playhead so what you're
  // looking at is ready first; the rest fill in serially as each finishes.
  useEffect(() => {
    const anyPreparing = Object.values(popoutPreviews).some((p) => p?.preparing);
    if (anyPreparing) return;
    // pending = a pop-out clip with no overlay yet, OR one whose geometry/timing changed since its
    // overlay was baked (sig mismatch) — i.e. it was just resized/cropped/trimmed and needs re-baking.
    const pending = allSequenceClips.filter((c) => {
      if (!(c.effects || []).some((e) => e.type === 'popout')) return false;
      const st = popoutPreviews[String(c.id)];
      if (st?.preparing || st?.error) return false;  // error → manual 再試行 from the inspector
      return popoutNeedsBake(c, currentFormat) || !st?.url;
    });
    if (!pending.length) return;
    const atHead = pending.find((c) =>
      currentTime >= Number(c.timeline_start || 0) - 0.05 && currentTime <= Number(c.timeline_end || 0) + 0.05);
    preparePopout(atHead || pending[0]);
  }, [allSequenceClips, popoutPreviews, preparePopout, currentTime, currentFormat]);

  // One-time migration of LEGACY pop-out clips (baked before the effect became an ordinary alpha
  // overlay clip): they carry an overlay_key but no params.box and still sit at their card box.
  // Move the card box into params.box and place the clip full-frame so its full-canvas .mov renders
  // 1:1 and is then freely editable. Guarded by `!box` so it runs once per clip (no loop).
  useEffect(() => {
    const legacy = allSequenceClips.filter((c) => {
      const eff = (c.effects || []).find((e) => e.type === 'popout');
      return Boolean(eff?.params?.overlay_key) && !eff?.params?.box;
    });
    if (!legacy.length) return;
    for (const c of legacy) {
      const box = (c.position as Box | null) || POPOUT_DEFAULT_BOX;
      const nextEffects = (c.effects || []).map((e) =>
        e.type === 'popout' ? { ...e, params: { ...(e.params || {}), box } } : e);
      updateSequenceClip(String(c.id), { effects: nextEffects, position: POPOUT_FULL_FRAME, crop: null });
    }
  }, [allSequenceClips, updateSequenceClip]);

  // Active pop-out overlay for the preview: the prepared popout clip covering `currentTime`.
  // The bake is two HW-decodable H.264 streams (color + matte-as-luma) played by two hidden
  // <video>s merged on a canvas — full-canvas geometry baked in, so lay it over the stage and
  // sync both clocks to the playhead. Local time = (t - clip start) + (clip source_start -
  // bake_start), because the bake covers a padded window. No per-frame matting, no VP9.
  const popoutVideoRef = useRef<HTMLVideoElement | null>(null);
  const popoutAlphaRef = useRef<HTMLVideoElement | null>(null);
  const activePopout = useMemo(() => {
    const popClips = allSequenceClips.filter((c) => (c.effects || []).some((e) => e.type === 'popout'));
    for (const c of popClips) {
      const url = popoutPreviews[String(c.id)]?.url;
      if (!url) continue;
      const ts = Number(c.timeline_start || 0), te = Number(c.timeline_end || 0);
      if (currentTime >= ts - 0.05 && currentTime <= te + 0.05) {
        const p = ((c.effects || []).find((e) => e.type === 'popout')?.params || {}) as Record<string, unknown>;
        const off = typeof p.bake_start === 'number'
          ? Math.max(0, Number(c.source_start || 0) - (p.bake_start as number)) : 0;
        // the canvas draws at the clip's display rect (margins are composed into it), so
        // moving/scaling the clip in web mode matches the native/export framing
        const pos = c.position || { x: 0, y: 0, width: 1, height: 1 };
        return { url, alphaUrl: `${url}&stream=alpha`, ts, off, pos };
      }
    }
    return null;
  }, [allSequenceClips, popoutPreviews, currentTime]);
  useEffect(() => {
    if (!activePopout) return;
    // Slave the overlay to the master playhead: play WITH the main preview, pause WHEN it pauses,
    // and seek to the exact frame while scrubbing. During playback only correct large drift so we
    // don't re-seek every frame (which would stutter). Color and alpha share encoder settings and
    // keyframes, so the same corrections keep them within a frame of each other.
    const local = Math.max(0, currentTime - activePopout.ts + activePopout.off);
    for (const v of [popoutVideoRef.current, popoutAlphaRef.current]) {
      if (!v) continue;
      if (playing) {
        if (v.paused) { try { v.currentTime = local; } catch { /* seeking */ } v.play().catch(() => {}); }
        else if (Math.abs(v.currentTime - local) > 0.12) { try { v.currentTime = local; } catch { /* seeking */ } }
      } else {
        if (!v.paused) v.pause();
        if (Math.abs(v.currentTime - local) > 0.05) { try { v.currentTime = local; } catch { /* seeking */ } }
      }
    }
  }, [activePopout, currentTime, playing]);

  // Draw the (playhead-controlled) overlay onto a canvas each frame: color video first, then cut
  // it by the matte video (its LUMA is the alpha) via an SVG luminanceToAlpha filter on an
  // offscreen canvas + destination-in. drawImage renders even a PAUSED/seeked video reliably —
  // a bare paused <video> can stay blank — so the popout shows while scrubbing AND freezes when
  // the main preview is paused. A legacy .webm (own alpha, no matte track) just skips the cut.
  const popoutCanvasRef = useRef<HTMLCanvasElement | null>(null);
  const popoutLumaRef = useRef<HTMLCanvasElement | null>(null);
  useEffect(() => {
    if (!activePopout) return;
    let raf = 0;
    const draw = () => {
      const v = popoutVideoRef.current, a = popoutAlphaRef.current, c = popoutCanvasRef.current;
      if (v && c && v.videoWidth && v.videoHeight) {
        if (c.width !== v.videoWidth) c.width = v.videoWidth;
        if (c.height !== v.videoHeight) c.height = v.videoHeight;
        const ctx = c.getContext('2d');
        if (ctx) {
          ctx.clearRect(0, 0, c.width, c.height);
          try {
            ctx.drawImage(v, 0, 0, c.width, c.height);
            if (a && a.videoWidth && a.readyState >= 2) {
              let off = popoutLumaRef.current;
              if (!off) { off = document.createElement('canvas'); popoutLumaRef.current = off; }
              if (off.width !== c.width) off.width = c.width;
              if (off.height !== c.height) off.height = c.height;
              const octx = off.getContext('2d');
              if (octx) {
                octx.clearRect(0, 0, off.width, off.height);
                octx.filter = 'url(#dan-popout-luma-alpha)';
                octx.drawImage(a, 0, 0, off.width, off.height);
                octx.filter = 'none';
                ctx.globalCompositeOperation = 'destination-in';
                ctx.drawImage(off, 0, 0);
                ctx.globalCompositeOperation = 'source-over';
              }
            }
          } catch { /* frame not ready */ }
        }
      }
      raf = requestAnimationFrame(draw);
    };
    raf = requestAnimationFrame(draw);
    return () => cancelAnimationFrame(raf);
  }, [activePopout]);

  // Speech-following captions (karaoke / typewriter) auto-sync to the actual voice — no manual
  // step. Whenever such a caption lacks up-to-date per-word timings for its current position, we
  // derive them once (debounced). Keyed by id+span+animation so a moved or re-styled caption
  // re-syncs but it never loops (the words we write don't change the key).
  const autoSyncSigRef = useRef<Map<string, string>>(new Map());
  useEffect(() => {
    if (!onSyncCaptionAudio) return;
    const need = allSequenceClips
      .filter((c) => {
        if (c.track !== 'caption' && typeof c.text !== 'string') return false;
        const anim = (c.style as CaptionDesign | null | undefined)?.animation;
        // タイプ（前半→後半）は書いた区切りで出す。声の語で区切り直すと1〜2字ずつ出てしまうので合わせない
        // （2026-11-28 本人「1文字ずつ出す字幕はやめてください」）。合わせるのは語ごとに光るカラオケだけ。
        if (anim !== 'karaoke') return false;
        // Words that already spell this caption were written on purpose (Dan's 前半→後半 reveal, or an
        // earlier sync): keep them. Re-syncing replaced Dan's parts with Whisper words that no longer
        // spell the text, and every editor tab started a full-recording Whisper run (2026-11-28).
        const ws = (c as { words?: { text: string }[] | null }).words;
        if (ws?.length && ws.map((w) => w.text).join('').replace(/\s/g, '') === String(c.text || '').replace(/\s/g, '')) return false;
        const sig = `${c.timeline_start}|${c.timeline_end}|${anim}`;
        return autoSyncSigRef.current.get(String(c.id)) !== sig;
      })
      .map((c) => String(c.id));
    if (!need.length) return;
    const timer = window.setTimeout(async () => {
      const byId = new Map(allSequenceClips.map((c) => [String(c.id), c]));
      need.forEach((id) => {
        const c = byId.get(id);
        if (!c) return;
        const anim = (c.style as CaptionDesign | null | undefined)?.animation;
        autoSyncSigRef.current.set(id, `${c.timeline_start}|${c.timeline_end}|${anim}`);
      });
      try {
        const map = await onSyncCaptionAudio(need);
        Object.entries(map).forEach(([cid, words]) => {
          updateSequenceClips(new Set([cid]), { words: words && words.length ? words : null });
        });
      } catch {
        need.forEach((id) => autoSyncSigRef.current.delete(id)); // allow a retry on the next change
      }
    }, 700);
    return () => window.clearTimeout(timer);
  }, [allSequenceClips, onSyncCaptionAudio, updateSequenceClips]);

  // Insert a new clip from a dragged source asset at the drop time/lane. Video assets only for
  // now (the dominant case; the material list is video-content). The video lands on the 'video'
  // track at the dropped lane's layer (0 = fullscreen, higher = overlay/PiP) and its AUDIO lands
  // on the 'audio' track, A/V-linked (shared link_id) so they move/trim/delete together. The
  // clip spans the asset's FULL length (no cap) from source 0, so the whole material is placed.
  // 素材を落とした所に置く。動画は映像と音の組、絵は映像の段に1つ、音は音の段に1つ（2026-11-26 本人「ドラッグアンドドロップでも
  // 入れれるようにして」。前は動画しか置けず、音や絵は落としても何も起きなかった）。種類と違う段に落とした時は、その種類の
  // 新しい段に置く（音を映像の段に落としても、映像の段には入れない）。
  const insertSequenceClip = useCallback(
    (payload: { id: string; kind?: string; duration?: number | string | null; label?: string | null }, dropTime: number, zoneArg: 'visual' | 'audio', layerArg: number) => {
      const kind = payload.kind;
      if (kind !== 'video' && kind !== 'image' && kind !== 'audio') return;
      const want: 'visual' | 'audio' = kind === 'audio' ? 'audio' : 'visual';
      const lanesNow = computeClipLanes(editSequence?.tracks || []);
      let zone = zoneArg, layer = layerArg;
      if (zone !== want) {
        const used = [...lanesNow.values()].filter((l) => l.zone === want).map((l) => l.layer);
        zone = want;
        layer = used.length ? Math.max(...used) + 1 : want === 'audio' ? 1 : 0;
      }
      const rawLen = Number(payload.duration);
      const len = kind !== 'image' && Number.isFinite(rawLen) && rawLen > 0 ? rawLen : DROP_DEFAULT_LEN;
      const start = Math.max(0, Number(dropTime) || 0);
      const ts = Number(start.toFixed(2)), te = Number((start + len).toFixed(2)), se = Number(len.toFixed(2));
      const label = payload.label || '素材';
      const mainNow = mainLayerOf(editSequence?.tracks || [], lanesNow);
      const toMain = zone === 'visual' && (mainNow === null ? layer === 0 : layer === mainNow);
      const clips: NonNullable<ClipClipboard>['clips'] = [];
      if (kind === 'audio') {
        const role = len <= 3 ? 'sfx' : 'bgm';
        clips.push({ clip: { id: `clip_${makeId()}`, asset_id: payload.id, label, source_start: 0, source_end: se, timeline_start: ts, timeline_end: te, track: 'audio', layer, role }, trackId: '', trackType: 'audio', zone: 'audio', layer });
      } else if (kind === 'image') {
        clips.push({ clip: { id: `clip_${makeId()}`, asset_id: payload.id, label, source_start: 0, source_end: se, timeline_start: ts, timeline_end: te, track: 'video', layer, composition: layer > 0 ? 'overlay' : 'fullscreen' }, trackId: '', trackType: 'video', zone: 'visual', layer, main: toMain });
      } else {
        const linkId = `lk_${makeId()}`;
        clips.push({ clip: { id: `clip_${makeId()}`, asset_id: payload.id, label, source_start: 0, source_end: se, timeline_start: ts, timeline_end: te, track: 'video', layer, composition: layer > 0 ? 'overlay' : 'fullscreen', link_id: linkId }, trackId: '', trackType: 'video', zone: 'visual', layer, main: toMain });
        clips.push({ clip: { id: `clip_${makeId()}`, asset_id: payload.id, label, source_start: 0, source_end: se, timeline_start: ts, timeline_end: te, track: 'audio', layer: 0, role: 'dialogue', link_id: linkId }, trackId: '', trackType: 'audio', zone: 'audio', layer: 0 });
      }
      const title = titleSourceForAsset?.(payload.id);
      if (kind !== 'audio' && title?.ae_text) {
        const picture = clips[0].clip;
        if (kind === 'image' && title.ae_scene) {
          Object.assign(picture, { asset_id: null, scene: title.ae_scene, fit: 'contain', scene_offset: 0 });
        } else {
          picture.ae_text = title.ae_text;
          if (title.envato) Object.assign(picture, { envato: { ...title.envato, at: ts } });
        }
      }
      // 置き方は貼り付けと同じ: 詰める ON でメインの段へ落としたら、一番近いつなぎ目（遠ければ落とした所で切って）に
      // 割り込む。それ以外は重なる相手を消さずに空いている段へ（前は重ねて置くだけで、下の物が見えなくなっていた）。
      let at = ts;
      if (rippleOn && toMain && editSequence) {
        const pts = editPoints(editSequence, (c) => { const l = lanesNow.get(String(c.id)); return !(l?.zone === 'visual' && l.layer === mainNow); });
        const rect = timelineRef.current?.getBoundingClientRect();
        const tol = rect && timelineDuration ? (24 / rect.width) * timelineDuration : 0.5;
        let near = pts[0] ?? at;
        for (const p of pts) if (Math.abs(p - at) < Math.abs(near - at)) near = p;
        if (Math.abs(near - at) <= tol) at = near;
      }
      const src: NonNullable<ClipClipboard> = { clips, annotations: [], origin: ts, end: te };
      placeClipCopiesRef.current?.(src, at - ts, rippleOn && toMain ? 'insert' : 'free');
      return Number(len);
    },
    [editSequence, rippleOn, timelineDuration, titleSourceForAsset]
  );

  // パソコンのファイル・チャットの添付を、この部屋の素材にしてから置く（素材の一覧を読み直してから置く。波形と再生に要る）。
  // 何個か落としたら、落とした所から順に後ろへつなげて置く。
  // タイムラインの外にファイルを落としても、ブラウザがそのファイルを開いてエディターから離れないようにする
  useEffect(() => {
    const stop = (e: DragEvent) => { if (e.dataTransfer && Array.from(e.dataTransfer.types).includes('Files')) e.preventDefault(); };
    window.addEventListener('dragover', stop);
    window.addEventListener('drop', stop);
    return () => { window.removeEventListener('dragover', stop); window.removeEventListener('drop', stop); };
  }, []);
  const importAndInsert = useCallback(async (
    sources: Array<{ file?: File; dan?: DanDragFile }>, dropTime: number, zone: 'visual' | 'audio', layer: number,
  ) => {
    if (!roomId || sources.length === 0) return;
    const tid = toast.loading(sources.length > 1 ? `${sources.length}個の素材を取り込んでいます…` : '素材を取り込んでいます…');
    const assets: Array<{ id: string; kind?: string; metadata?: { duration?: number }; filename?: string }> = [];
    try {
      for (const s of sources) {
        let res: Response;
        if (s.file) {
          const body = new FormData();
          body.append('file', s.file, s.file.name);
          res = await fetch(`/api/v1/production-assets/upload?room_id=${encodeURIComponent(roomId)}`, { method: 'POST', credentials: 'include', body });
        } else if (s.dan) {
          res = await fetch('/api/v1/production-assets/import-file', {
            method: 'POST', credentials: 'include', headers: { 'Content-Type': 'application/json' },
            body: JSON.stringify({ room_id: roomId, url: s.dan.url, name: s.dan.name }),
          });
        } else continue;
        if (!res.ok) throw new Error((await res.text()).slice(0, 160));
        assets.push(await res.json());
      }
      await onExternalEditRef.current?.();
      let t = dropTime;
      for (const a of assets) {
        // 前に置いた物が画面に入ってから次を置く（置く決め方は今のタイムラインを土台にするので、続けて置くと前の物が消える）
        await new Promise((r) => setTimeout(r, 60));
        const len = insertSequenceClipRef.current?.({ id: a.id, kind: a.kind, duration: a.metadata?.duration, label: a.filename }, t, zone, layer);
        t += Number(len) || DROP_DEFAULT_LEN;
      }
      toast.success(assets.length > 1 ? `${assets.length}個の素材を置きました` : '素材を置きました', { id: tid });
    } catch (error) {
      toast.error('素材を取り込めませんでした', { id: tid, description: String(error).slice(0, 160) });
    }
  }, [roomId]);
  const insertSequenceClipRef = useRef(insertSequenceClip);
  useEffect(() => { insertSequenceClipRef.current = insertSequenceClip; }, [insertSequenceClip]);

  // ── 効果音を自分で入れる（2026-11-14 本人「使いたい効果音を全部消しちゃった状態では自分で追加する術がない」）──
  // 一覧の音をこの作品の素材にしてから（同じ名前があればそれを使う）、音の段に置く。段は、置く所が空いている
  // 効果音の段（無ければ声の段より上の空いた段、それも無ければ新しい段）。音量は同じ音の既存の置き方に合わせる。
  const xmlDownload = roomId && contentId && editSequence && (
    <TimelineXmlDownload room={roomId} content={contentId} title={title} sequence={editSequence} />
  );
  const [envatoOpen, setEnvatoOpen] = useState(false);
  useEffect(() => { if (new URLSearchParams(window.location.search).get('envato') === '1') setEnvatoOpen(true); }, []);
  const [sfxOpen, setSfxOpen] = useState(false);
  const [keysOpen, setKeysOpen] = useState(false);
  const addSfx = useCallback(async (item: SfxItem, at: number, layerArg?: number) => {
    if (!roomId) return;
    let assetId = item.in_room_asset_id;
    if (!assetId) {
      try {
        const res = await fetch('/api/v1/production-assets/sfx-library/use', {
          method: 'POST', credentials: 'include', headers: { 'Content-Type': 'application/json' },
          body: JSON.stringify({ room_id: roomId, source_room_id: item.source_room_id, source_asset_id: item.source_asset_id }),
        });
        if (!res.ok) throw new Error((await res.text()).slice(0, 160));
        assetId = String((await res.json()).id);
        await onExternalEditRef.current?.(); // 素材の一覧を読み直す（波形と再生に要る）
      } catch (error) {
        toast.error('効果音を入れられませんでした', { description: String(error).slice(0, 160) });
        return;
      }
    }
    const len = Math.max(0.05, Number(item.duration) || 1);
    const t0 = Math.max(0, Number(at) || 0);
    const r = (v: number) => Number(v.toFixed(3));
    const id = `clip_${makeId()}`;
    setEditSequence((current) => {
      const base = current || { tracks: [] };
      const tracks = (base.tracks || []).map((t) => ({ ...t, clips: [...(t.clips || [])] }));
      const lanes = computeClipLanes(tracks);
      const audioClips = tracks.filter((t) => t.type === 'audio').flatMap((t) => t.clips || []);
      const layerOf = (c: SequenceClip) => lanes.get(String(c.id))?.layer ?? Number(c.layer ?? 0);
      const isFree = (layer: number) => !audioClips.some((c) => layerOf(c) === layer && c.timeline_start < t0 + len - 0.001 && c.timeline_end > t0 + 0.001);
      const sfxLayers = Array.from(new Set(audioClips.filter((c) => c.role === 'sfx' || c.role === 'se').map(layerOf))).sort((a, b) => a - b);
      const used = Array.from(new Set(audioClips.map(layerOf)));
      const top = used.length ? Math.max(...used) : 0;
      let layer = layerArg;
      if (layer === undefined) {
        layer = sfxLayers.find(isFree);
        if (layer === undefined) for (let l = 1; l <= top; l += 1) if (isFree(l)) { layer = l; break; }
        if (layer === undefined) layer = top + 1;
      }
      const same = audioClips.filter((c) => c.asset_id === assetId && Number.isFinite(c.volume as number)).map((c) => Number(c.volume)).sort((a, b) => a - b);
      const volume = same.length ? same[Math.floor(same.length / 2)] : 0.5;
      const clip: SequenceClip = {
        id, asset_id: assetId!, label: `SE ${item.name}`, track: 'audio', role: 'sfx', layer, volume,
        source_start: 0, source_end: r(len), timeline_start: r(t0), timeline_end: r(t0 + len),
      };
      let at = tracks.find((t) => t.type === 'audio' && (t.clips || []).some((c) => c.role === 'sfx' || c.role === 'se'))
        || tracks.find((t) => t.type === 'audio');
      if (!at) { at = { id: `tk_${makeId()}`, type: 'audio', clips: [] }; tracks.push(at); }
      at.clips = [...(at.clips || []), clip];
      const nextDuration = Math.max(0, ...tracks.flatMap((t) => (t.clips || []).map((c) => c.timeline_end || 0)));
      return { ...base, tracks, duration: Number(nextDuration.toFixed(3)) };
    });
    selectSequenceClip(id);
  }, [roomId, selectSequenceClip]);

  // While a material is dragged over the timeline, show a live ghost of where it will land
  // (and how long it is) so it's visually clear it entered — even before the button is
  // released. The drag payload isn't readable during dragover (HTML5), so the source side
  // stashes the asset on window at dragstart; we read its duration for the ghost width.
  const dropTimeFromEvent = useCallback((clientX: number) => {
    const rect = timelineRef.current?.getBoundingClientRect();
    if (!rect || !timelineDuration) return null;
    const frac = (clientX - rect.left) / rect.width;
    return clamp(frac * timelineDuration, 0, timelineDuration);
  }, [timelineDuration]);

  // 引きずっている物の種類（映像の段か音の段か）。引きずっている間は中身を読めないので、素材の一覧とチャットの側が
  // window に置いた物と、パソコンのファイルの種類（items の type）で決める。分からなければ null（どの段でも受ける）。
  const dragKindNow = (dt: DataTransfer): 'video' | 'image' | 'audio' | null => {
    const types = Array.from(dt.types);
    if (types.includes(SFX_DND_TYPE)) return 'audio';
    if (types.includes(ASSET_DND_TYPE)) {
      const k = (window as unknown as { __danDragAsset?: { kind?: string } }).__danDragAsset?.kind;
      return k === 'audio' || k === 'image' || k === 'video' ? k : 'video';
    }
    if (types.includes(DAN_FILE_DND_TYPE)) { const f = window.__danDragFile; return f ? mediaKindOfName(f.name || f.url) || mediaKindOfName(f.url) : null; }
    if (types.includes('Files')) {
      const it = Array.from(dt.items || []).find((x) => x.kind === 'file');
      return it ? mediaKindOfName('', it.type) : null;
    }
    return null;
  };
  const acceptsDrop = (dt: DataTransfer) => {
    const types = Array.from(dt.types);
    return types.includes(SFX_DND_TYPE) || types.includes(ASSET_DND_TYPE) || types.includes(DAN_FILE_DND_TYPE) || types.includes('Files');
  };

  const handleLaneDragOver = useCallback((event: React.DragEvent, lane: TimelineLane) => {
    if (!acceptsDrop(event.dataTransfer)) return;
    event.preventDefault();
    event.dataTransfer.dropEffect = 'copy';
    const kind = dragKindNow(event.dataTransfer);
    const isSfx = Array.from(event.dataTransfer.types).includes(SFX_DND_TYPE);
    // 効果音は音の段だけ。ほかは種類の段に落ちた時だけ影を出す（違う段に落としたら、その種類の新しい段に置く）
    if (isSfx && lane.zone !== 'audio') { event.dataTransfer.dropEffect = 'none'; setDropPreview(null); return; }
    if (kind && lane.zone !== (kind === 'audio' ? 'audio' : 'visual')) { setDropPreview(null); return; }
    const start = dropTimeFromEvent(event.clientX);
    if (start === null) return;
    const dragged = (window as unknown as { __danDragAsset?: { duration?: number | string | null } }).__danDragAsset || null;
    const rawLen = Number(dragged?.duration);
    const len = kind !== 'image' && Number.isFinite(rawLen) && rawLen > 0 ? rawLen : DROP_DEFAULT_LEN;
    setDropPreview({ zone: lane.zone, layer: lane.layer, start, len });
  }, [dropTimeFromEvent]);

  const handleLaneDrop = useCallback(
    (event: React.DragEvent, lane: TimelineLane) => {
      setDropPreview(null);
      const dt = event.dataTransfer;
      const sfxRaw = dt.getData(SFX_DND_TYPE);
      if (sfxRaw) {
        event.preventDefault();
        const t = dropTimeFromEvent(event.clientX);
        if (t === null || lane.zone !== 'audio') return;
        try { void addSfx(JSON.parse(sfxRaw) as SfxItem, t, lane.layer); } catch { /* 壊れた印は無視 */ }
        return;
      }
      const raw = dt.getData(ASSET_DND_TYPE);
      if (raw) {
        event.preventDefault();
        let payload: { id: string; kind?: string; duration?: number | string | null; label?: string | null };
        try { payload = JSON.parse(raw); } catch { return; }
        const dropTime = dropTimeFromEvent(event.clientX);
        if (dropTime === null) return;
        insertSequenceClip(payload, dropTime, lane.zone, lane.layer);
        return;
      }
      // チャットに貼った添付
      const danRaw = dt.getData(DAN_FILE_DND_TYPE);
      if (danRaw) {
        event.preventDefault();
        endDanFileDrag();
        let f: DanDragFile;
        try { f = JSON.parse(danRaw); } catch { return; }
        const dropTime = dropTimeFromEvent(event.clientX);
        if (dropTime === null) return;
        if (!mediaKindOfName(f.name || '') && !mediaKindOfName(f.url)) { toast.error('動画・画像・音のファイルだけ置けます'); return; }
        void importAndInsert([{ dan: f }], dropTime, lane.zone, lane.layer);
        return;
      }
      // パソコンのファイル（エクスプローラー・Finder から）
      const files = Array.from(dt.files || []);
      if (files.length) {
        event.preventDefault();
        const dropTime = dropTimeFromEvent(event.clientX);
        if (dropTime === null) return;
        const ok = files.filter((f) => mediaKindOfName(f.name, f.type));
        if (ok.length < files.length) toast.error('動画・画像・音のファイルだけ置けます', { description: files.filter((f) => !ok.includes(f)).map((f) => f.name).join('、').slice(0, 160) });
        if (ok.length) void importAndInsert(ok.map((file) => ({ file })), dropTime, lane.zone, lane.layer);
      }
    },
    [insertSequenceClip, dropTimeFromEvent, addSfx, importAndInsert]
  );

  // DaVinci/Premiere-style overwrite: place the dragged clip at its new range and trim,
  // delete, or split any same-lane (same-track+layer) neighbour it now overlaps. With A/V
  // link on, the dragged clip's linked partner (same link_id) gets the SAME shift and
  // overwrites its own lane too. Computed from the drag-start snapshot (non-cumulative).
  // Shared commit for any set of "moved" clips (single drag or multi-clip block): place each
  // moved clip at its new fields and overwrite same-lane (track+layer) NON-moved neighbours it
  // now overlaps — trim the overhang, delete if fully covered, or split if covered in the
  // middle (DaVinci/Premiere overwrite). The overlap-aware target lookup lets several moved
  // clips on one lane each overwrite their own neighbour.
  const commitMovedSet = useCallback((snap: EditSequence, moved: Map<string, Partial<SequenceClip>>) => {
    setEditSequence(retimeCaptionCuts(snap, overwriteMoved(snap, moved as Map<string, Partial<SequenceClip> & Record<string, unknown>>, computeClipLanes(snap.tracks || [])) as EditSequence));
  }, []);
  // 動かしたクリップを置く。Ctrl/⌘ を押していなければ、重なる相手を消さずに空いている段へ逃がす（Final Cut と同じ）。
  // fixed は段を変えないクリップ（端を伸ばしているクリップ）。2026-11-25 本人「置いただけで下にあった映像や音声が消滅する」
  const placeMovedSet = useCallback((snap: EditSequence, moved: Map<string, Partial<SequenceClip>>, fixed?: Set<string>, overwrite = overwriteRef.current) => {
    if (overwrite) { commitMovedSet(snap, moved); return; }
    const lanes = computeClipLanes(snap.tracks || []);
    const free = resolveFree(snap, moved as Map<string, Partial<SequenceClip> & Record<string, unknown>>, lanes, { fixed, locked: lockedLanesRef.current, extra: annPlacementsRef.current });
    commitMovedSet(snap, free as Map<string, Partial<SequenceClip>>);
  }, [commitMovedSet]);

  // ── コピー・切り取り・貼り付け・複製（2026-11-14 本人「クリップのコピペや複製もできるようにして」）──
  // 写しは元のクリップの中身を全部持ち（字幕の文字・書体、場面、音量、切り抜き…）、新しい id と、
  // A/V の組なら組ごとの新しい link_id を付ける。置く段は元の段のまま（Premiere・DaVinci と同じ）。
  // 置いた所で同じ段の別クリップと重なれば、動かした時と同じ上書き（commitMovedSet）で切り詰める。
  const [hasClipClipboard, setHasClipClipboard] = useState(false);
  const clipClipboardRef = useRef<ClipClipboard>(null);

  // 選んでいる物（A/V リンクが入っていれば相方も）を、段の情報つきで集める。
  const buildCopySource = useCallback((clipIdList: string[], annIdList: string[]) => {
    const seq = editSequence;
    const annIds = new Set(annIdList);
    const clipIdSet = new Set(clipIdList);
    const lanes = computeClipLanes(seq?.tracks || []);
    const all = (seq?.tracks || []).flatMap((t) => (t.clips || []).map((c) => ({ clip: c, trackId: t.id, trackType: t.type })));
    if (linkAV && clipIdSet.size > 0) {
      const linkIds = new Set(all.filter((x) => clipIdSet.has(x.clip.id) && x.clip.link_id).map((x) => x.clip.link_id));
      all.forEach((x) => { if (x.clip.link_id && linkIds.has(x.clip.link_id)) clipIdSet.add(x.clip.id); });
    }
    // メインの映像を写す時は、その上に乗っている字幕・絵・モザイク・別に録った声も一緒に写す（Final Cut の
    // つながったクリップと同じ）。カメラの音を消して声を別に入れた所で、写した方だけ声が抜けていた（2026-11-25）。
    const riders = new Set<string>();
    if (linkAV && clipIdSet.size > 0 && seq) {
      for (const id of riderIds(seq, [...clipIdSet], lanes, mainLayerOf(seq.tracks || [], lanes))) {
        riders.add(id);
        clipIdSet.add(id);
      }
    }
    const mainNow = seq ? mainLayerOf(seq.tracks || [], lanes) : null;
    const clips = all.filter((x) => clipIdSet.has(x.clip.id)).map((x) => {
      const l = lanes.get(String(x.clip.id)) || { zone: (x.trackType === 'audio' ? 'audio' : 'visual') as 'visual' | 'audio', layer: Number(x.clip.layer ?? 0) };
      return { ...x, clip: JSON.parse(JSON.stringify(x.clip)) as SequenceClip, zone: l.zone, layer: l.layer, rider: riders.has(String(x.clip.id)), main: l.zone === 'visual' && l.layer === mainNow };
    });
    const anns = annotations.filter((a) => annIds.has(a.id)).map((a) => JSON.parse(JSON.stringify(a)) as ReviewAnnotation);
    const starts = [...clips.map((x) => x.clip.timeline_start), ...anns.map((a) => a.start)];
    const ends = [...clips.map((x) => x.clip.timeline_end), ...anns.map((a) => a.end ?? a.start + 0.5)];
    if (starts.length === 0) return null;
    return { clips, annotations: anns, origin: Math.min(...starts), end: Math.max(...ends) };
  }, [annotations, editSequence, linkAV]);

  const gatherSelectionForCopy = useCallback(() => buildCopySource(
    selectedSequenceClipIds.length > 0 ? selectedSequenceClipIds : selectedSequenceClipId ? [selectedSequenceClipId] : [],
    selectedIds.length > 0 ? selectedIds : selectedId ? [selectedId] : [],
  ), [buildCopySource, selectedId, selectedIds, selectedSequenceClipId, selectedSequenceClipIds]);

  // 写しを shift 秒ずらして置く（純粋な計算。状態は変えない）。mode:
  //  'free'      重なる相手を消さずに、空いている段へ逃がして置く（ふだんの貼り付け・複製）
  //  'insert'    写しの頭の時刻で全部の段を写しの長さだけ後ろへずらしてから置く（割り込み。Premiere の挿入）
  //  'overwrite' 同じ段の重なった所を上書き（Ctrl+Alt+V）
  //  'none'      重ねて置くだけ（Alt で引きずる複製の出だし。そのあとの引きずりが置き方を受け持つ）
  const buildClipCopies = useCallback((
    baseSeq: EditSequence | null,
    baseAnns: ReviewAnnotation[],
    src: NonNullable<ClipClipboard>,
    shift: number,
    mode: 'free' | 'insert' | 'overwrite' | 'none',
  ): { clipIds: string[]; annIds: string[]; seq: EditSequence | null; anns: ReviewAnnotation[] } => {
    const r = (v: number) => Number(v.toFixed(2));
    const newClipIds: string[] = [];
    let anns = baseAnns;
    let base = baseSeq;
    if (mode === 'insert' && base) {
      const lanes0 = computeClipLanes(base.tracks || []);
      const an = clipboardAnchor(src);
      const P = Math.max(0, an.origin + shift);
      const ins = insertBlock(base, baseAnns, P, an.end - an.origin, lanes0, mainLayerOf(base.tracks || [], lanes0), makeId);
      base = ins.seq;
      anns = ins.anns;
    }
    let nextSeq: EditSequence | null = base;
    if (src.clips.length > 0 && base) {
      const lanes = computeClipLanes(base.tracks || []);
      // 音声の段は詰めて並べる作り（computeClipLanes）なので、写しを足す前に今の段を全部のクリップに
      // 書き込んで固定する。そうしないと写しが入った段にいた元のクリップが別の段へ押し出される。
      const tracks = (base.tracks || []).map((t) => ({
        ...t,
        clips: (t.clips || []).map((c) => {
          const l = lanes.get(String(c.id));
          return t.type === 'audio' && l && !Number.isFinite(c.layer as number) ? { ...c, layer: l.layer } : c;
        }),
      }));
      const linkMap = new Map<string, string>();
      const moved = new Map<string, Partial<SequenceClip>>();
      for (const item of src.clips) {
        const baseId = String(item.clip.id).split('__')[0];
        const id = `${baseId}__c_${makeId()}`;
        let link: string | null | undefined = item.clip.link_id;
        if (link) {
          if (!linkMap.has(link)) linkMap.set(link, `lk_${makeId()}`);
          link = linkMap.get(link);
        }
        const copy: SequenceClip = {
          ...item.clip,
          id,
          link_id: link ?? item.clip.link_id ?? null,
          timeline_start: r(Math.max(0, item.clip.timeline_start + shift)),
          timeline_end: r(Math.max(0, item.clip.timeline_start + shift) + (item.clip.timeline_end - item.clip.timeline_start)),
          layer: item.layer,
        };
        if (!item.clip.link_id) delete copy.link_id;
        if (copy.locked) copy.locked = false;
        let target = tracks.find((t) => t.id === item.trackId);
        if (!target) target = tracks.find((t) => t.type === item.trackType);
        if (!target) { target = { id: `${item.trackType}_${makeId()}`, type: item.trackType, clips: [] }; tracks.push(target); }
        target.clips = [...(target.clips || []), copy];
        newClipIds.push(id);
        moved.set(id, {});
      }
      const snap: EditSequence = { ...base, tracks };
      const lanesSnap = computeClipLanes(tracks);
      if (mode === 'none') {
        const nextDuration = Math.max(0, ...tracks.flatMap((t) => (t.clips || []).map((c) => c.timeline_end || 0)));
        nextSeq = { ...snap, duration: Number(nextDuration.toFixed(3)) };
      } else {
        const placeMoved = mode === 'overwrite' ? moved
          : resolveFree(snap, moved as unknown as Map<string, Record<string, unknown>>, lanesSnap, { locked: lockedLanesRef.current, extra: annPlacementsRef.current }) as unknown as Map<string, Partial<SequenceClip>>;
        nextSeq = overwriteMoved(snap, placeMoved as unknown as Map<string, Record<string, unknown>>, lanesSnap) as EditSequence;
      }
    }
    const annIds: string[] = [];
    if (src.annotations.length > 0) {
      const now = new Date().toISOString();
      const copies = src.annotations.map((a) => {
        const d = (a.data || {}) as { keyframes?: Keyframe[]; track_boxes?: Record<string, number[]> };
        const data = {
          ...d,
          ...(d.keyframes ? { keyframes: d.keyframes.map((k) => ({ ...k, t: r(k.t + shift) })) } : {}),
          ...(d.track_boxes ? { track_boxes: Object.fromEntries(Object.entries(d.track_boxes).map(([k, v]) => [String(r(Number(k) + shift)), v])) } : {}),
        };
        return { ...a, id: makeId(), created_at: now, start: r(Math.max(0, a.start + shift)), end: a.end == null ? a.end : r(Math.max(0, a.end + shift)), data };
      });
      anns = [...anns, ...copies];
      annIds.push(...copies.map((a) => a.id));
    }
    return { clipIds: newClipIds, annIds, seq: baseSeq && nextSeq ? retimeCaptionCuts(baseSeq, nextSeq) : nextSeq, anns };
  }, []);

  // 写しを置いて、写しを選んだ状態にする。置いた写しの id と、置いた後の形を返す。
  const placeClipCopies = useCallback((
    src: NonNullable<ClipClipboard>,
    shift: number,
    mode: 'free' | 'insert' | 'overwrite' | 'none',
  ): { clipIds: string[]; seq: EditSequence | null } => {
    const res = buildClipCopies(editSequence, annotations, src, shift, mode);
    if (res.seq !== editSequence) setEditSequence(res.seq);
    if (res.anns !== annotations) setAnnotations(res.anns);
    if (res.clipIds.length > 0) {
      setSelectedId(null);
      setSelectedIds([]);
      setSelectedSequenceClipIds(res.clipIds);
      setSelectedSequenceClipId(res.clipIds[res.clipIds.length - 1]);
    } else if (res.annIds.length > 0) {
      setSelectedSequenceClipId(null);
      setSelectedSequenceClipIds([]);
      setSelectedIds(res.annIds);
      setSelectedId(res.annIds[res.annIds.length - 1]);
    }
    return { clipIds: res.clipIds, seq: res.seq };
  }, [editSequence, annotations, buildClipCopies]);
  placeClipCopiesRef.current = placeClipCopies;

  const copySelectedClips = useCallback((): boolean => {
    const got = gatherSelectionForCopy();
    if (!got) return false;
    clipClipboardRef.current = got;
    setHasClipClipboard(true);
    return true;
  }, [gatherSelectionForCopy]);

  // 貼り付け: 写した物のうち一番早い所を再生位置（赤線）に合わせ、間隔はそのままで元の段に置く。
  // 詰める ON でメインの映像を写していれば、赤線の所に割り込む（後ろが全部ずれる。赤線がクリップの途中なら切って割り込む）。
  // それ以外は重なる相手を消さずに空いている段へ。Ctrl+Shift+V はいつも割り込み、Ctrl+Alt+V は上書き。
  const pasteClips = useCallback((how?: 'insert' | 'overwrite' | 'free') => {
    const src = clipClipboardRef.current;
    if (!src) return;
    setPlaying(false);
    const mode = how || (rippleOn && src.clips.some((x) => x.main) ? 'insert' : 'free');
    placeClipCopies(src, Number(liveTimeRef.current.toFixed(2)) - clipboardAnchor(src).origin, mode);
  }, [placeClipCopies, rippleOn]);

  // 複製: 選んだ物のすぐ後ろに写しを置く。メインの映像なら後ろに割り込む（詰める ON の時）。クリップボードは変えない。
  const duplicateSelectedClips = useCallback(() => {
    const got = gatherSelectionForCopy();
    if (!got) return;
    const an = clipboardAnchor(got);
    placeClipCopies(got, an.end - an.origin, rippleOn && got.clips.some((x) => x.main) ? 'insert' : 'free');
  }, [gatherSelectionForCopy, placeClipCopies, rippleOn]);

  useEffect(() => {
    const onKey = (event: KeyboardEvent) => {
      const target = event.target as HTMLElement | null;
      if (target?.closest('input, textarea, select, [contenteditable]:not([contenteditable="false"])')) return;
      if (!(event.ctrlKey || event.metaKey)) return;
      const k = event.key.toLowerCase();
      if (k !== 'c' && k !== 'x' && k !== 'v' && k !== 'd') return;
      if (event.altKey && k !== 'v') return;
      // チャットなどの文字を選んでいる時の Ctrl+C はブラウザのコピーのまま
      const sel = window.getSelection?.();
      if ((k === 'c' || k === 'x') && sel && !sel.isCollapsed && String(sel).trim()) return;
      if (k === 'c') { if (copySelectedClips()) event.preventDefault(); return; }
      if (k === 'x') { if (copySelectedClips()) { event.preventDefault(); deleteSelected(); } return; }
      if (k === 'v') {
        if (clipClipboardRef.current) { event.preventDefault(); pasteClips(event.altKey ? 'overwrite' : event.shiftKey ? 'insert' : undefined); }
        return;
      }
      if (k === 'd') { event.preventDefault(); duplicateSelectedClips(); }
    };
    window.addEventListener('keydown', onKey);
    return () => window.removeEventListener('keydown', onKey);
  }, [copySelectedClips, deleteSelected, duplicateSelectedClips, pasteClips]);

  const applyDragOverwrite = useCallback((draggedId: string, fields: Partial<SequenceClip>, mode: 'start' | 'end' | 'move' = 'move') => {
    const snap = dragSnapshotRef.current;
    if (!snap) return;
    const allOrig = (snap.tracks || []).flatMap((t) => (t.clips || []).map((c) => ({ ...c, track: c.track || t.type })));
    const original = allOrig.find((c) => c.id === draggedId);
    if (!original) return;
    const r = (v: number) => Number(v.toFixed(2));

    // Build the set of clips being moved (dragged + its linked partner) with their new fields.
    const moved = new Map<string, Partial<SequenceClip>>();
    moved.set(draggedId, fields);
    const partner = linkAV && original.link_id
      ? allOrig.find((c) => c.id !== draggedId && c.link_id === original.link_id)
      : null;
    if (partner) {
      // Mirror the drag to the linked partner. CRITICAL: only shift the partner's SOURCE when
      // the dragged clip's source is also changing (a trim of the start/end handle). On a pure
      // MOVE (timeline shifts, source stays) the partner's source must NOT shift — otherwise
      // its timeline and source move by the same delta and cancel out, so the audio looks moved
      // but plays the exact same content at the same instant (the "voice doesn't follow" bug).
      const dStart = Number(fields.timeline_start ?? original.timeline_start) - original.timeline_start;
      const dEnd = Number(fields.timeline_end ?? original.timeline_end) - original.timeline_end;
      const pf: Partial<SequenceClip> = {};
      if (fields.timeline_start !== undefined) {
        pf.timeline_start = r(partner.timeline_start + dStart);
        if (fields.source_start !== undefined && Number.isFinite(partner.source_start as number)) {
          pf.source_start = r(Number(partner.source_start || 0) + sourceAdvance(partner, dStart));
        }
      }
      if (fields.timeline_end !== undefined) {
        pf.timeline_end = r(partner.timeline_end + dEnd);
        if (fields.source_end !== undefined && Number.isFinite(partner.source_end as number)) {
          pf.source_end = r(Number(partner.source_end || 0) + sourceAdvance(partner, dEnd));
        }
      }
      // Collision avoidance: the partner follows the drag automatically (you didn't grab it), so
      // it must NOT delete other clips it lands on. If its new range overlaps a clip on its lane,
      // bump it down to the first free lane (auto-created — a clip on a new layer makes its lane).
      const pStart = Number(pf.timeline_start ?? partner.timeline_start);
      const pEnd = Number(pf.timeline_end ?? partner.timeline_end);
      const lanes = computeClipLanes(snap.tracks || []);
      const pLane = lanes.get(String(partner.id)) || { zone: 'visual' as const, layer: partner.layer ?? 0 };
      // 引きずったクリップが自分の段で上書きする相手が A/V の組なら、その相方も上書きしてよい
      // （映像だけ切り詰めて声が残り、相方の声と2つ重なって鳴るのを防ぐ。Alt で引きずる複製で
      // 元の組に重ねた時も同じ）。
      const dLane = laneKeyOf(lanes, draggedId, fields.layer ?? undefined);
      const dStart2 = Number(fields.timeline_start ?? original.timeline_start);
      const dEnd2 = Number(fields.timeline_end ?? original.timeline_end);
      const overwrittenLinks = new Set(allOrig
        .filter((c) => c.id !== draggedId && c.id !== partner.id && c.link_id && laneKeyOf(lanes, c.id) === dLane &&
          dEnd2 > c.timeline_start + 0.001 && dStart2 < c.timeline_end - 0.001)
        .map((c) => c.link_id as string));
      const overlapsAt = (L: number) => allOrig.some((c) => {
        const cl = lanes.get(String(c.id));
        if (L === pLane.layer && c.link_id && overwrittenLinks.has(c.link_id)) return false;
        return c.id !== partner.id && !moved.has(c.id) && cl?.zone === pLane.zone && cl.layer === L &&
          pEnd > c.timeline_start + 0.001 && pStart < c.timeline_end - 0.001;
      });
      let pLayer = pLane.layer;
      let guard = 0;
      while (overlapsAt(pLayer) && guard++ < 50) pLayer += 1;
      if (pLayer !== pLane.layer) pf.layer = pLayer;
      moved.set(partner.id, pf);
    }
    // メインの映像を動かす時は、上に乗っている字幕・絵・モザイク・別に録った声も一緒に動かす（Final Cut の
    // つながったクリップと同じ。2026-11-25 本人「その上についてるクリップが付いてこない」）
    if (mode === 'move' && linkAV) {
      const lanesR = computeClipLanes(snap.tracks || []);
      const d = Number(fields.timeline_start ?? original.timeline_start) - original.timeline_start;
      if (Math.abs(d) > 1e-6) {
        for (const id of riderIds(snap, [...moved.keys()], lanesR, mainLayerOf(snap.tracks || [], lanesR))) {
          const c = allOrig.find((x) => x.id === id);
          if (!c || moved.has(id)) continue;
          moved.set(id, { timeline_start: r(c.timeline_start + d), timeline_end: r(c.timeline_end + d) });
        }
      }
    }
    // 端を伸ばしているクリップは段を変えない。動かしたクリップは重ならない段へ（Ctrl/⌘ の間は上書き）
    placeMovedSet(snap, moved, mode === 'move' ? undefined : new Set([draggedId]));
  }, [linkAV, placeMovedSet]);

  // Block move: shift every selected clip (+ A/V-link partners) by the SAME timeline delta,
  // preserving their relative spacing and source ranges (a move, not a trim). Non-moved
  // neighbours the block now overlaps get trimmed/deleted/split just like a single-clip move.
  // Computed from the drag-start snapshot (non-cumulative); clamped so the earliest clip
  // never crosses 0.
  // 段の上下（2026-11-17 本人「複数選んだ状態でレーンの上下に移動できるように」）: laneShift は、つかんだ
  // クリップの段（zone）で何段動かすか（+ = 上の段＝前へ）。その段にあるクリップだけを同じ段数だけずらし、
  // 並びの外へ出る分は新しい段になる。別の段（映像をつかんだ時の音声など）のクリップは時刻だけ動く。
  const applyBlockMove = useCallback((delta: number, ids: string[], laneShift?: { zone: 'visual' | 'audio'; steps: number; layers: number[] }) => {
    const snap = dragSnapshotRef.current;
    if (!snap) return;
    const r = (v: number) => Number(v.toFixed(2));
    const allOrig = (snap.tracks || []).flatMap((t) => t.clips || []);
    const set = new Set(ids);
    if (linkAV) {
      const linkIds = new Set(allOrig.filter((c) => set.has(c.id) && c.link_id).map((c) => c.link_id));
      allOrig.forEach((c) => { if (c.link_id && linkIds.has(c.link_id)) set.add(c.id); });
    }
    const lanes = computeClipLanes(snap.tracks || []);
    // 選んだメインの映像に乗っている物も一緒に動かす（段は変えない）
    const riders = new Set(linkAV ? riderIds(snap, [...set], lanes, mainLayerOf(snap.tracks || [], lanes)) : []);
    const inSet = allOrig.filter((c) => set.has(c.id));
    if (inSet.length === 0) return;
    const minStart = Math.min(...inSet.map((c) => c.timeline_start), ...allOrig.filter((c) => riders.has(c.id)).map((c) => c.timeline_start));
    const eff = Math.max(delta, -minStart); // keep the block at/after t=0
    const shiftOf = blockLaneShift(inSet.map((c) => lanes.get(String(c.id))), laneShift);
    const moved = new Map<string, Partial<SequenceClip>>();
    inSet.forEach((c, i) => {
      const f: Partial<SequenceClip> = { timeline_start: r(c.timeline_start + eff), timeline_end: r(c.timeline_end + eff) };
      const layer = shiftOf[i];
      if (layer !== null) f.layer = layer;
      moved.set(c.id, f);
    });
    if (Math.abs(eff) > 1e-6) for (const c of allOrig) if (riders.has(c.id)) moved.set(c.id, { timeline_start: r(c.timeline_start + eff), timeline_end: r(c.timeline_end + eff) });
    placeMovedSet(snap, moved);
  }, [linkAV, placeMovedSet]);

  // Alt で引きずる複製の出だしの状態。動かさずに離したら写しを取り消す（元の上に重なったまま残さない）。
  const altDupRef = useRef<{ before: EditSequence | null; origIds: string[]; moved: boolean } | null>(null);

  const startSequenceClipDrag = useCallback(
    (event: React.PointerEvent, clip: SequenceClip, mode: SequenceClipDrag['mode']) => {
      if (event.button !== 0) return; // let right-drag fall through to rubber-band select
      event.preventDefault();
      event.stopPropagation();
      // 鍵を掛けた段のクリップは選べない・動かせない
      if (isLockedClip(clip.id)) return;
      // 切る道具（C）: 押した所で切る。Shift を押していれば、その時刻の全部の段を切る
      if (timelineTool === 'razor') {
        const rect = timelineRef.current?.getBoundingClientRect();
        if (!rect || !timelineDuration) return;
        let t = ((event.clientX - rect.left) / rect.width) * timelineDuration;
        const tol = (8 / rect.width) * timelineDuration;
        if (snapEnabled && Math.abs(t - liveTimeRef.current) < tol) t = liveTimeRef.current;
        t = Math.round(t * fps) / fps;
        if (event.shiftKey) splitClipAtTime(t, undefined, lockedLanesRef.current);
        else splitClipAtTime(t, new Set([clip.id]));
        return;
      }
      // If the grabbed clip is already part of a multi-selection, keep the whole selection and
      // move it as a block. Otherwise (re)select just this clip (shift/ctrl toggles into a set).
      const additive = event.shiftKey || event.ctrlKey || event.metaKey;
      const inMulti = !additive && selectedSequenceClipIds.length > 1 && selectedSequenceClipIds.includes(clip.id);
      if (!inMulti) selectSequenceClip(clip.id, additive);
      else { const mentionFor = useClipMentionStore.getState().picking; if (mentionFor) mentionClip(mentionFor, clip.id); }
      dragSelectionRef.current = inMulti ? [...selectedSequenceClipIds] : [clip.id];
      const startLane = clipLanes.get(String(clip.id)) || { zone: 'visual' as const, layer: clip.layer ?? 0 };
      dragLayerRef.current = startLane.layer;
      dragLaneGeomRef.current = laneGeomRef.current.map((g) => ({ ...g })); // freeze for stable hit-testing
      // 段の並びも止める（引きずる間に空の段が増えて、つかんだ段がずれないように）
      setLaneFreeze({
        visual: timelineLanes.filter((l) => l.zone === 'visual').map((l) => l.layer),
        audio: timelineLanes.filter((l) => l.zone === 'audio').map((l) => l.layer),
      });
      overwriteRef.current = event.ctrlKey || event.metaKey;
      // クリップを押す・引きずる・端を伸ばすだけでは再生位置を動かさない（Premiere・DaVinci と同じ）。
      // 再生位置が動くのは目盛りの帯と何もない所を押した時だけ（2026-11-17 本人の指摘）。
      dragSnapshotRef.current = editSequence;
      toolDragRef.current = null;
      altInsertRef.current = null;
      if (editSequence && timelineTool === 'select' && mode !== 'move' && !inMulti && !additive
        && sequenceAssetMap.get(String(clip.asset_id))?.graphic) {
        const edge = graphicEdge(editSequence, clip.id, mode, clipLanes,
          id => !!sequenceAssetMap.get(id)?.graphic, annPlacementsRef.current);
        if (edge) toolDragRef.current = { tool: 'graphic', snap: editSequence, edge };
      }
      // ロール（N）・スリップ（Y）・スライド（U）
      const captionEdge = timelineTool === 'select' && !inMulti && mode !== 'move'
        && (clip.track === 'caption' || typeof clip.text === 'string');
      if (editSequence && !additive && (captionEdge || timelineTool === 'roll' || timelineTool === 'slip' || timelineTool === 'slide')) {
        const lanesNow = clipLanes;
        const ids = linkAV ? withPartners(editSequence, [clip.id]) : [clip.id];
        if ((captionEdge || timelineTool === 'roll') && mode !== 'move') {
          const nb = touchingNeighbor(editSequence, clip.id, mode, lanesNow);
          if (nb && (!captionEdge || nb.track === 'caption' || typeof nb.text === 'string')) {
            const nbIds = linkAV ? withPartners(editSequence, [String(nb.id)]) : [String(nb.id)];
            toolDragRef.current = mode === 'end'
              ? { tool: 'roll', snap: editSequence, ids, prevIds: ids, nextIds: nbIds, room: { minStart: -Infinity, maxEnd: Infinity } }
              : { tool: 'roll', snap: editSequence, ids, prevIds: nbIds, nextIds: ids, room: { minStart: -Infinity, maxEnd: Infinity } };
          }
        } else if (timelineTool === 'slip' && mode === 'move') {
          toolDragRef.current = { tool: 'slip', snap: editSequence, ids, prevIds: [], nextIds: [], room: { minStart: 0, maxEnd: Infinity } };
        } else if (timelineTool === 'slide' && mode === 'move') {
          const prev = touchingNeighbor(editSequence, clip.id, 'start', lanesNow);
          const next = touchingNeighbor(editSequence, clip.id, 'end', lanesNow);
          const riders = linkAV ? riderIds(editSequence, ids, lanesNow, mainLayer) : [];
          const all = [...ids, ...riders];
          toolDragRef.current = {
            tool: 'slide', snap: editSequence, ids: all,
            prevIds: prev ? (linkAV ? withPartners(editSequence, [String(prev.id)]) : [String(prev.id)]) : [],
            nextIds: next ? (linkAV ? withPartners(editSequence, [String(next.id)]) : [String(next.id)]) : [],
            room: trimRoom(editSequence, clip.id, lanesNow, new Set(all), annPlacementsRef.current),
          };
        }
      }
      if (editSequence && inMulti && timelineTool === 'select' && mode !== 'move') {
        const selection = selectionRoll(editSequence, selectedSequenceClipIds, clip.id, mode, clipLanes,
          linkAV, isLockedClip, annPlacementsRef.current);
        if (selection) toolDragRef.current = { tool: 'roll', snap: editSequence, ids: selectedSequenceClipIds, ...selection };
      }
      // Alt（Mac は Option）を押しながら真ん中をつかむと、写しを作って写しの方を引きずる
      // （Premiere・DaVinci と同じ）。元のクリップはその場に残る。詰める ON でメインの映像なら、写しを
      // つなぎ目に割り込ませる（後ろが全部ずれる）。
      let dragId = clip.id;
      if (event.altKey && mode === 'move' && !additive && !toolDragRef.current) {
        const src = buildCopySource(dragSelectionRef.current, []);
        if (src && src.clips.length > 0 && rippleOn && mainLayer !== null && src.clips.some((x) => x.main)) {
          altInsertRef.current = { src, before: editSequence, anns: annotations, moved: false, lastIds: [] };
        } else if (src && src.clips.length > 0) {
          const placed = placeClipCopies(src, 0, 'none');
          const idx = src.clips.findIndex((x) => x.clip.id === clip.id);
          if (placed.seq && idx >= 0 && placed.clipIds[idx]) {
            dragId = placed.clipIds[idx];
            // 写しの相方（A/V の組）は applyDragOverwrite が link_id で連れて行くので、
            // 引きずる組は選んでいたクリップの写しだけにする。
            const origIds = [...dragSelectionRef.current];
            const picked = new Set(origIds);
            // 乗っている物の写しも引きずる組に入れて、一緒に動かす
            dragSelectionRef.current = src.clips
              .map((x, i) => (picked.has(x.clip.id) || x.rider ? placed.clipIds[i] : null))
              .filter((x): x is string => !!x);
            dragSnapshotRef.current = placed.seq;
            altDupRef.current = { before: editSequence, origIds, moved: false };
          }
        }
      }
      // 詰める（リップル）: メインの段のクリップをつかんだ時。相方の音声をつかんでもメインの映像として扱う。
      // メインのクリップを何本か選んでいれば、まとめて抜いて詰め、つなぎ目に差し込む。
      rippleDragRef.current = null;
      if (rippleOn && mainLayer !== null && !altDupRef.current && !altInsertRef.current && !toolDragRef.current && editSequence) {
        const all = (editSequence.tracks || []).flatMap((t) => t.clips || []);
        const isMainId = (id: string) => { const l = clipLanes.get(String(id)); return l?.zone === 'visual' && l.layer === mainLayer; };
        const headOf = (id: string): SequenceClip | undefined => {
          const c = all.find((x) => x.id === id);
          if (!c) return undefined;
          if (isMainId(c.id)) return c;
          return linkAV && c.link_id ? all.find((x) => x.id !== c.id && x.link_id === c.link_id && isMainId(x.id)) : undefined;
        };
        const head = headOf(clip.id);
        if (head) {
          const partnersOf = (h: SequenceClip) => (linkAV && h.link_id ? all.filter((c) => c.id !== h.id && c.link_id === h.link_id).map((c) => c.id) : []);
          let groups: string[][] = [[head.id, ...partnersOf(head)]];
          if (dragSelectionRef.current.length > 1) {
            const heads = new Map<string, SequenceClip>();
            for (const id of dragSelectionRef.current) { const h = headOf(id); if (h) heads.set(h.id, h); }
            const carried = new Set<string>();
            for (const h of heads.values()) { carried.add(h.id); for (const p of partnersOf(h)) carried.add(p); }
            const riders = new Set(riderIds(editSequence, [...carried], clipLanes, mainLayer));
            const others = dragSelectionRef.current.filter((id) => !carried.has(id) && !riders.has(id));
            groups = others.length ? [] : [...heads.values()].map((h) => [h.id, ...partnersOf(h)]);
          }
          if (groups.length) rippleDragRef.current = { ids: [head.id, ...partnersOf(head)], groups, anns: annotations };
        }
      }
      setSequenceClipDrag({
        id: dragId,
        mode,
        startClientX: event.clientX,
        startClientY: event.clientY,
        // Zone/lane = the lane the clip is SHOWN on (computeClipLanes). Clips usually carry no
        // `track` field — keying off it put every audio clip in the visual zone, so dragging an
        // audio clip down never matched an audio lane and it couldn't change lanes.
        zone: startLane.zone,
        originalLayer: startLane.layer,
        originalTimelineStart: clip.timeline_start,
        originalTimelineEnd: clip.timeline_end,
        originalSourceStart: Number(clip.source_start || 0),
        originalSourceEnd: Number(clip.source_end || 0),
      });
      // pointer capture is best-effort; the window pointermove/up listeners drive
      // the drag regardless, so a throw here must not abort starting the drag.
      try {
        (event.currentTarget as HTMLElement).setPointerCapture(event.pointerId);
      } catch {
        /* ignore */
      }
    },
    [editSequence, clipLanes, selectSequenceClip, mentionClip, selectedSequenceClipIds, buildCopySource, placeClipCopies, rippleOn, mainLayer, linkAV, annotations,
      isLockedClip, timelineTool, timelineDuration, snapEnabled, fps, splitClipAtTime, timelineLanes, sequenceAssetMap]
  );

  useEffect(() => {
    if (!sequenceClipDrag || !timelineDuration) return;
    const moveDrag = (event: PointerEvent) => {
      const rect = timelineRef.current?.getBoundingClientRect();
      if (!rect) return;
      const delta = ((event.clientX - sequenceClipDrag.startClientX + dragScrollDx()) / rect.width) * timelineDuration;
      const clip = allSequenceClips.find((item) => item.id === sequenceClipDrag.id);
      if (!clip) return;
      if (altDupRef.current && Math.abs(event.clientX - sequenceClipDrag.startClientX) + Math.abs(event.clientY - sequenceClipDrag.startClientY) >= 3) altDupRef.current.moved = true;
      if (altDupRef.current && !altDupRef.current.moved) return;
      overwriteRef.current = event.ctrlKey || event.metaKey;
      const snapTolR = (8 / rect.width) * timelineDuration;
      // カーソルの高さから行き先の段。一番上の映像の段より上（目盛りの所）・一番下の音声の段より下へ引くと、
      // その分だけ新しい段になる（何段でも上げ下げできる。2026-11-25 本人「上のレーンに1つ分しか持っていけない」）
      const pickLayer = (yIn: number): number | null => {
        const geomP = dragLaneGeomRef.current || laneGeomRef.current;
        const zone = sequenceClipDrag.zone;
        const hit = geomP.find((g) => g.zone === zone && yIn >= g.top + 8 && yIn < g.bottom - 8);
        if (hit) return hit.layer;
        const zl = geomP.filter((g) => g.zone === zone);
        if (!zl.length) return null;
        const maxL = Math.max(...zl.map((g) => g.layer));
        if (zone === 'visual' && yIn < zl[0].top) return maxL + 1 + Math.floor((zl[0].top - yIn) / 36);
        if (zone === 'audio' && yIn > zl[zl.length - 1].bottom) return maxL + 1 + Math.floor((yIn - zl[zl.length - 1].bottom) / 36);
        return null;
      };
      // Alt で写しを引きずってメインに割り込む: 一番近いつなぎ目に写しを差し込み、後ろを全部ずらす（黄色い線）
      const ai = altInsertRef.current;
      if (ai) {
        if (!ai.moved && Math.abs(event.clientX - sequenceClipDrag.startClientX) + Math.abs(event.clientY - sequenceClipDrag.startClientY) < 3) return;
        ai.moved = true;
        const lanesB = computeClipLanes(ai.before?.tracks || []);
        const pts = editPoints(ai.before || {}, (c) => { const l = lanesB.get(String(c.id)); return !(l?.zone === 'visual' && l.layer === mainLayer); });
        const anc = clipboardAnchor(ai.src).origin;
        const rawStart = anc + delta;
        let P = pts[0] ?? 0;
        for (const p of pts) if (Math.abs(p - rawStart) < Math.abs(P - rawStart)) P = p;
        const res = buildClipCopies(ai.before, ai.anns, ai.src, P - anc, 'insert');
        ai.lastIds = res.clipIds;
        setEditSequence(res.seq);
        setAnnotations(res.anns);
        setRippleMarker(P);
        return;
      }
      // ロール・スリップ・スライド
      const td = toolDragRef.current;
      if (td && td.tool !== 'graphic') {
        const durOf = (c: { asset_id?: unknown; source_duration?: unknown; kind?: unknown }) => {
          const asset = sequenceAssetMap.get(String(c.asset_id || ''));
          if (asset?.kind === 'image' || c.kind === 'image') return Number.POSITIVE_INFINITY;
          return Number(asset?.metadata?.duration) || Number(c.source_duration) || Number.POSITIVE_INFINITY;
        };
        let d = delta;
        if (td.tool === 'roll') {
          const edge = sequenceClipDrag.mode === 'end' ? sequenceClipDrag.originalTimelineEnd : sequenceClipDrag.originalTimelineStart;
          if (snapEnabled && Math.abs(edge + d - liveTimeRef.current) < snapTolR) d = liveTimeRef.current - edge;
          d = clamp(d, td.room.minStart, td.room.maxEnd);
          setEditSequence(retimeCaptionCuts(td.snap, applyRoll(td.snap, td.prevIds, td.nextIds, d, durOf).seq));
        } else if (td.tool === 'slip') {
          setEditSequence(retimeCaptionCuts(td.snap, applySlip(td.snap, td.ids, d, durOf).seq));
        } else {
          setEditSequence(retimeCaptionCuts(td.snap, applySlide(td.snap, td.ids, td.prevIds, td.nextIds, d, durOf, td.room).seq));
        }
        return;
      }
      // 詰める（リップル）: メインのクリップの端を動かすと後ろの全部の段が付いてくる。真ん中をつかんで横に動かすと、
      // 抜いて詰め、一番近いつなぎ目に差し込む（並べ替え）。Ctrl/⌘ を押している間と、別の段へ動かした時は前の上書き。
      const rip = rippleDragRef.current;
      const ripSnap = dragSnapshotRef.current;
      if (rip && ripSnap) {
        let overwrite = event.ctrlKey || event.metaKey;
        if (!overwrite && sequenceClipDrag.mode === 'move') {
          const yIn = event.clientY - rect.top;
          const pk = pickLayer(yIn);
          if (pk !== null && pk !== sequenceClipDrag.originalLayer) overwrite = true;
        }
        const head = (ripSnap.tracks || []).flatMap((t) => t.clips || []).find((c) => c.id === rip.ids[0]);
        if (head && !overwrite) {
          const lanesSnap = computeClipLanes(ripSnap.tracks || []);
          const ha = head.timeline_start, hb = head.timeline_end;
          let res: { seq: EditSequence; anns: ReviewAnnotation[] };
          if (sequenceClipDrag.mode === 'move') {
            const hostIds = rip.groups.map((g) => g[0]);
            const allSnap = (ripSnap.tracks || []).flatMap((t) => t.clips || []);
            const blockStart = Math.min(...allSnap.filter((c) => hostIds.includes(c.id)).map((c) => c.timeline_start));
            const pts = insertPoints(ripSnap, rip.ids, lanesSnap, mainLayer, hostIds);
            const rawStart = (Number.isFinite(blockStart) ? blockStart : ha) + delta;
            let P = pts[0] ?? 0;
            for (const p of pts) if (Math.abs(p - rawStart) < Math.abs(P - rawStart)) P = p;
            res = rippleMoveGroups(ripSnap, rip.anns, rip.groups, P, lanesSnap, mainLayer);
            setRippleMarker(P);
          } else if (rip.groups.length > 1) {
            // 何本か選んで端を動かした: 一番後ろの組から順に同じだけ伸び縮みさせ、後ろを詰める（前の組を動かすと後ろの組も付いてくる）
            const allSnap = (ripSnap.tracks || []).flatMap((t) => t.clips || []);
            const heads = rip.groups.map((g) => ({ g, h: allSnap.find((c) => c.id === g[0]) })).filter((x): x is { g: string[]; h: SequenceClip } => !!x.h)
              .sort((x, y) => y.h.timeline_start - x.h.timeline_start);
            let seqN = ripSnap; let annsN = rip.anns;
            for (const { g, h } of heads) {
              const asset = sequenceAssetMap.get(String(h.asset_id || ''));
              const image = asset?.kind === 'image' || (h as { kind?: string }).kind === 'image';
              const video = !!h.asset_id && !image && Number(h.source_end || 0) > Number(h.source_start || 0) + 1e-6;
              const sp = Number(h.speed) > 0 ? Number(h.speed) : 1;
              const dur = Number(asset?.metadata?.duration) || Number(h.source_duration) || Number(h.source_end || 0);
              const len = h.timeline_end - h.timeline_start;
              const d = sequenceClipDrag.mode === 'end'
                ? clamp(delta, -(len - 0.1), video ? Math.max(0, dur - Number(h.source_end || 0)) / sp : Number.POSITIVE_INFINITY)
                : clamp(delta, -(video ? Number(h.source_start || 0) / sp : image ? h.timeline_start : 0), len - 0.1);
              const one = rippleTrim(seqN, annsN, g, sequenceClipDrag.mode, d, computeClipLanes(seqN.tracks || []), mainLayer);
              seqN = one.seq; annsN = one.anns;
            }
            res = { seq: seqN, anns: annsN };
          } else {
            const hAsset = sequenceAssetMap.get(String(head.asset_id || ''));
            const hImage = hAsset?.kind === 'image' || (head as { kind?: string }).kind === 'image';
            const hVideo = !!head.asset_id && !hImage && Number(head.source_end || 0) > Number(head.source_start || 0) + 1e-6;
            const hSpeed = Number(head.speed) > 0 ? Number(head.speed) : 1;
            const hDur = Number(hAsset?.metadata?.duration) || Number(head.source_duration) || Number(head.source_end || 0);
            // 吸い付く所: 赤線と、このクリップの上にある字幕などの端（後ろは動くので使わない）
            const tg: number[] = snapEnabled ? [Number(currentTime.toFixed(3))] : [];
            if (snapEnabled) for (const c of (ripSnap.tracks || []).flatMap((t) => t.clips || [])) {
              if (rip.ids.includes(c.id)) continue;
              for (const e of [c.timeline_start, c.timeline_end]) if (e > ha + 0.05 && e < hb - 0.05) tg.push(e);
            }
            const tol = (8 / rect.width) * timelineDuration;
            const snapT = (t: number) => { let best = t; let bd = tol; for (const g of tg) { const dd = Math.abs(t - g); if (dd < bd) { bd = dd; best = g; } } return best; };
            if (sequenceClipDrag.mode === 'end') {
              const grow = hVideo ? Math.max(0, hDur - Number(head.source_end || 0)) / hSpeed : Number.POSITIVE_INFINITY;
              const d = clamp(snapT(hb + delta) - hb, -(hb - ha - 0.1), grow);
              res = rippleTrim(ripSnap, rip.anns, rip.ids, 'end', d, lanesSnap, mainLayer);
            } else {
              const grow = hVideo ? Number(head.source_start || 0) / hSpeed : hImage ? Number.POSITIVE_INFINITY : 0;
              const d = clamp(snapT(ha + delta) - ha, -grow, hb - ha - 0.1);
              res = rippleTrim(ripSnap, rip.anns, rip.ids, 'start', d, lanesSnap, mainLayer);
            }
          }
          (rip as { applied?: boolean }).applied = true;
          setEditSequence(retimeCaptionCuts(ripSnap, res.seq));
          setAnnotations(res.anns);
          return;
        }
        // 上書きに切り替えた: 詰めた時に動かしたモザイクなどを戻してから前のやり方で動かす
        if ((rip as { applied?: boolean }).applied) { (rip as { applied?: boolean }).applied = false; setAnnotations(rip.anns); }
        setRippleMarker(null);
      }
      // 端を引っ張ると中身（素材の時刻）も一緒に動く。伸ばせるのは素材のある所まで（Premiere と同じ）。
      // 絵（画像）と止め絵には素材の時刻が無いので、長さだけ変わる。
      const dragAsset = sequenceAssetMap.get(String(clip.asset_id || ''));
      const isImage = dragAsset?.kind === 'image' || (clip as { kind?: string }).kind === 'image';
      const isStill = isImage || sequenceClipDrag.originalSourceEnd <= sequenceClipDrag.originalSourceStart + 1e-6;
      const isVideoClip = !!clip.asset_id && !isStill;
      const dragSpeed = Number((clip as { speed?: number }).speed) > 0 ? Number((clip as { speed?: number }).speed) : 1;
      const sourceDuration = Number(dragAsset?.metadata?.duration) || clip.source_duration
        || Math.max(Number(clip.source_end || 0), sequenceClipDrag.originalSourceEnd);
      // Magnet: snap a time to the nearest neighbour edge / playhead / ends within ~8px. Returns the
      // time unchanged when snapping is off or nothing is close (so free movement still works).
      const exclude = new Set(dragSelectionRef.current.length > 1 ? dragSelectionRef.current : [sequenceClipDrag.id]);
      if (td?.tool === 'graphic') {
        if (td.edge.left) exclude.add(td.edge.left);
        if (td.edge.right) exclude.add(td.edge.right);
      }
      const snapTargets: number[] = snapEnabled ? [0, sequenceDuration, Number(currentTime.toFixed(3))] : [];
      if (snapEnabled) for (const c of allSequenceClips) { if (exclude.has(c.id)) continue; snapTargets.push(c.timeline_start, c.timeline_end); }
      const snapTol = (8 / rect.width) * timelineDuration;
      const snap = (t: number) => {
        let best = t; let bd = snapTol;
        for (const g of snapTargets) { const d = Math.abs(t - g); if (d < bd) { bd = d; best = g; } }
        return best;
      };
      if (td?.tool === 'graphic') {
        setEditSequence(resizeGraphic(td.snap, td.edge, snap(td.edge.at + delta)));
        return;
      }
      // 何本か選んで端をつかんだら、選んだ全部の同じ側の端を同じだけ伸び縮みさせる（2026-11-26 本人。Premiere と同じ）。
      // 吸い付きはつかんだクリップの端で決め、それぞれ素材の外・隣の手前で止まる（Ctrl/⌘ の間は上書き）。
      if (sequenceClipDrag.mode !== 'move' && dragSelectionRef.current.length > 1 && dragSnapshotRef.current) {
        const snapSeq = dragSnapshotRef.current;
        const edge = sequenceClipDrag.mode === 'end' ? sequenceClipDrag.originalTimelineEnd : sequenceClipDrag.originalTimelineStart;
        const d = snap(edge + delta) - edge;
        const ids = linkAV ? withPartners(snapSeq, dragSelectionRef.current) : [...dragSelectionRef.current];
        const durOf = (c: { asset_id?: unknown; source_duration?: unknown; kind?: unknown }) => {
          const asset = sequenceAssetMap.get(String(c.asset_id || ''));
          if (asset?.kind === 'image' || c.kind === 'image') return Number.POSITIVE_INFINITY;
          return Number(asset?.metadata?.duration) || Number(c.source_duration) || Number.POSITIVE_INFINITY;
        };
        const moved = multiTrimMoved(snapSeq, ids, sequenceClipDrag.mode, d, durOf, computeClipLanes(snapSeq.tracks || []), annPlacementsRef.current, overwriteRef.current);
        placeMovedSet(snapSeq, moved as Map<string, Partial<SequenceClip>>, new Set(ids));
        return;
      }
      // The dragged clip moves/resizes freely; applyDragOverwrite then trims, deletes, or
      // splits any same-lane neighbour it now overlaps (DaVinci/Premiere overwrite).
      if (sequenceClipDrag.mode === 'start') {
        const snappedStart = snap(sequenceClipDrag.originalTimelineStart + delta);
        // 左へは素材の頭まで（それより前を伸ばすと、中身が付いてこず再生がずれていた）
        const minStart = isVideoClip ? sequenceClipDrag.originalTimelineStart - sequenceClipDrag.originalSourceStart / dragSpeed : 0;
        // 隣のクリップの手前まで（Ctrl/⌘ の間は上書き）
        const roomS = !overwriteRef.current && dragSnapshotRef.current
          ? trimRoom(dragSnapshotRef.current, sequenceClipDrag.id, computeClipLanes(dragSnapshotRef.current.tracks || []), new Set(withPartners(dragSnapshotRef.current, [sequenceClipDrag.id])), annPlacementsRef.current).minStart
          : 0;
        const nextTimelineStart = clamp(snappedStart, Math.max(0, minStart, Math.min(roomS, sequenceClipDrag.originalTimelineStart)), sequenceClipDrag.originalTimelineEnd - 0.1);
        const effDelta = nextTimelineStart - sequenceClipDrag.originalTimelineStart;
        const fields: Partial<SequenceClip> = { timeline_start: Number(nextTimelineStart.toFixed(3)) };
        if (isVideoClip) {
          fields.source_start = Number(clamp(sequenceClipDrag.originalSourceStart + effDelta * dragSpeed, 0, sequenceClipDrag.originalSourceEnd - 0.1).toFixed(3));
        }
        // キーフレームはクリップの頭からの秒: 頭を動かしても、動きは画面の同じ時刻に残す
        const ksStart = sortedKeys(clip);
        if (ksStart.length && Math.abs(effDelta) > 1e-6) {
          const snapClip = (dragSnapshotRef.current?.tracks || []).flatMap((t) => t.clips || []).find((c) => c.id === sequenceClipDrag.id);
          const base = sortedKeys(snapClip || clip);
          fields.motion_keys = base.map((k) => ({ ...k, t: Number((k.t - effDelta).toFixed(4)) }));
        }
        applyDragOverwrite(sequenceClipDrag.id, fields, 'start');
      } else if (sequenceClipDrag.mode === 'end') {
        const snappedEnd = snap(sequenceClipDrag.originalTimelineEnd + delta);
        // 右へは素材の終わりまで
        const maxEnd = isVideoClip
          ? sequenceClipDrag.originalTimelineEnd + Math.max(0, sourceDuration - sequenceClipDrag.originalSourceEnd) / dragSpeed
          : Infinity;
        const roomE = !overwriteRef.current && dragSnapshotRef.current
          ? trimRoom(dragSnapshotRef.current, sequenceClipDrag.id, computeClipLanes(dragSnapshotRef.current.tracks || []), new Set(withPartners(dragSnapshotRef.current, [sequenceClipDrag.id])), annPlacementsRef.current).maxEnd
          : Infinity;
        // 最後のクリップは目盛りの外へも伸ばせる（全体が長くなる）
        const nextTimelineEnd = clamp(snappedEnd, sequenceClipDrag.originalTimelineStart + 0.1, Math.min(maxEnd, Math.max(roomE, sequenceClipDrag.originalTimelineEnd)));
        const effDelta = nextTimelineEnd - sequenceClipDrag.originalTimelineEnd;
        const fields: Partial<SequenceClip> = { timeline_end: Number(nextTimelineEnd.toFixed(3)) };
        if (isVideoClip) {
          fields.source_end = Number(clamp(sequenceClipDrag.originalSourceEnd + effDelta * dragSpeed, sequenceClipDrag.originalSourceStart + 0.1, sourceDuration).toFixed(3));
        } else if (isImage) {
          fields.source_end = Number((sequenceClipDrag.originalSourceStart + (nextTimelineEnd - sequenceClipDrag.originalTimelineStart)).toFixed(3));
        }
        applyDragOverwrite(sequenceClipDrag.id, fields, 'end');
      } else if (dragSelectionRef.current.length > 1) {
        // Block move: shift the whole selection together (time + lane steps). Magnet:
        // snap the BLOCK's leading or trailing edge (whichever is closer) to a neighbour/playhead/
        // end, using the original block bounds from the drag-start snapshot.
        let blockDelta = delta;
        if (snapEnabled) {
          const sel = new Set(dragSelectionRef.current);
          const selClips = (dragSnapshotRef.current?.tracks || [])
            .flatMap((t) => t.clips || [])
            .filter((c) => sel.has(c.id));
          if (selClips.length) {
            const blockStart = Math.min(...selClips.map((c) => c.timeline_start));
            const blockEnd = Math.max(...selClips.map((c) => c.timeline_end));
            const adjStart = snap(blockStart + delta) - (blockStart + delta);
            const adjEnd = snap(blockEnd + delta) - (blockEnd + delta);
            blockDelta = delta + (Math.abs(adjStart) <= Math.abs(adjEnd) ? adjStart : adjEnd);
          }
        }
        // 縦: カーソルが同じ種類（映像／音声）の別の段の中ほどに入ったら、その段数だけまとめて上下に動かす
        // （1つだけ動かす時と同じく、境目の近くでは切り替えない）
        const geomB = dragLaneGeomRef.current || laneGeomRef.current;
        const pickedB = pickLayer(event.clientY - rect.top);
        if (pickedB !== null) dragLayerRef.current = pickedB;
        const zoneLayers = Array.from(new Set(geomB.filter((g) => g.zone === sequenceClipDrag.zone).map((g) => g.layer))).sort((a, b) => a - b);
        const fromIdx = zoneLayers.indexOf(sequenceClipDrag.originalLayer);
        const maxZ = zoneLayers.length ? zoneLayers[zoneLayers.length - 1] : 0;
        const toIdx = dragLayerRef.current === null ? fromIdx
          : dragLayerRef.current > maxZ ? zoneLayers.length - 1 + (dragLayerRef.current - maxZ)
            : zoneLayers.indexOf(dragLayerRef.current);
        const steps = fromIdx >= 0 && toIdx >= 0 ? toIdx - fromIdx : 0;
        applyBlockMove(blockDelta, dragSelectionRef.current, steps ? { zone: sequenceClipDrag.zone, steps, layers: zoneLayers } : undefined);
      } else {
        const length = sequenceClipDrag.originalTimelineEnd - sequenceClipDrag.originalTimelineStart;
        const rawStart = sequenceClipDrag.originalTimelineStart + delta;
        // Snap whichever EDGE (leading or trailing) is closest to a target, so a clip clicks into
        // place against its neighbour on either side.
        const sStart = snap(rawStart);
        const sEnd = snap(rawStart + length);
        const snappedStart = Math.abs(sStart - rawStart) <= Math.abs(sEnd - (rawStart + length)) ? sStart : sEnd - length;
        const nextStart = clamp(snappedStart, 0, Math.max(0, timelineDuration - length));
        const fields: Partial<SequenceClip> = {
          timeline_start: Number(nextStart.toFixed(2)),
          timeline_end: Number((nextStart + length).toFixed(2)),
        };
        // Vertical: dropping onto another lane in the same zone changes the clip's layer.
        // Hysteresis — only switch when the cursor is well INSIDE another lane (a deadband
        // around each border), so jitter near a boundary doesn't flip the lane back and forth
        // (which would also reflow the lanes and fight the cursor).
        const picked = pickLayer(event.clientY - rect.top);
        if (picked !== null) dragLayerRef.current = picked;
        // ALWAYS carry the committed layer: applyDragOverwrite rebuilds the clip from the
        // drag-start snapshot, so omitting it (when the live layer already matches) would let
        // the overwrite revert the clip to its original layer — that was the frame-by-frame
        // lane oscillation. The frozen geometry + hysteresis keep the committed layer stable.
        if (dragLayerRef.current !== null) fields.layer = dragLayerRef.current;
        applyDragOverwrite(sequenceClipDrag.id, fields);
      }
    };
    const clearDrag = () => {
      const dup = altDupRef.current;
      altDupRef.current = null;
      const ai = altInsertRef.current;
      altInsertRef.current = null;
      if (ai && ai.moved && ai.lastIds.length) {
        setSelectedSequenceClipIds(ai.lastIds);
        setSelectedSequenceClipId(ai.lastIds[ai.lastIds.length - 1]);
      }
      toolDragRef.current = null;
      overwriteRef.current = false;
      setLaneFreeze(null);
      if (dup && !dup.moved) {
        // 動かさずに離した: 写しを取り消して、元のクリップを選んだ状態に戻す
        setEditSequence(dup.before);
        setSelectedSequenceClipIds(dup.origIds);
        setSelectedSequenceClipId(dup.origIds[dup.origIds.length - 1] ?? null);
      }
      setSequenceClipDrag(null);
      rippleDragRef.current = null;
      setRippleMarker(null);
      dragSnapshotRef.current = null;
      dragSelectionRef.current = [];
      dragLayerRef.current = null;
      dragLaneGeomRef.current = null;
    };
    window.addEventListener('pointermove', moveDrag);
    window.addEventListener('pointerup', clearDrag);
    window.addEventListener('pointercancel', clearDrag);
    return () => {
      window.removeEventListener('pointermove', moveDrag);
      window.removeEventListener('pointerup', clearDrag);
      window.removeEventListener('pointercancel', clearDrag);
    };
  }, [allSequenceClips, sequenceClipDrag, timelineDuration, applyDragOverwrite, applyBlockMove, snapEnabled, sequenceDuration, currentTime, mainLayer, sequenceAssetMap, buildClipCopies, linkAV, placeMovedSet]);

  // Rubber-band (marquee) select: while a right-drag is active, draw the rectangle and on
  // release select every clip bar (data-clip-id) whose on-screen box intersects it. A tiny
  // drag (< 5px) is treated as a no-op so a plain right-click doesn't change the selection.
  // Clear the drag ghost when the drag operation ends anywhere (drop, cancel, or leaving).
  useEffect(() => {
    const clear = () => setDropPreview(null);
    window.addEventListener('dragend', clear);
    window.addEventListener('drop', clear);
    return () => {
      window.removeEventListener('dragend', clear);
      window.removeEventListener('drop', clear);
    };
  }, []);

  const marqueeActive = marquee !== null;
  useEffect(() => {
    if (!marqueeActive) return;
    const move = (event: PointerEvent) => {
      const start = marqueeStartRef.current;
      if (start && (Math.abs(event.clientX - start.x) > 5 || Math.abs(event.clientY - start.y) > 5)) rightDragRef.current = true;
      setMarquee((m) => (m ? { ...m, x1: event.clientX, y1: event.clientY } : m));
    };
    const up = (event: PointerEvent) => {
      const start = marqueeStartRef.current;
      marqueeStartRef.current = null;
      setMarquee(null);
      if (!start) return;
      const left = Math.min(start.x, event.clientX), right = Math.max(start.x, event.clientX);
      const top = Math.min(start.y, event.clientY), bottom = Math.max(start.y, event.clientY);
      if (right - left < 5 && bottom - top < 5) return; // plain right-click, not a drag
      const intersects = (el: Element) => {
        const r = el.getBoundingClientRect();
        return r.right >= left && r.left <= right && r.bottom >= top && r.top <= bottom;
      };
      const clipIds: string[] = [];
      const annIds: string[] = [];
      // Marquee selects EVERY clip kind it covers — sequence clips AND annotation/blur clips.
      document.querySelectorAll('[data-clip-id]').forEach((el) => {
        if (intersects(el)) { const id = el.getAttribute('data-clip-id'); if (id) clipIds.push(id); }
      });
      // 細いクリップをまとめた帯: 帯の中で囲んだ範囲に掛かるクリップだけを選ぶ
      const track = timelineRef.current?.getBoundingClientRect();
      if (track && timelineDuration) {
        document.querySelectorAll('[data-clip-group]').forEach((el) => {
          if (!intersects(el)) return;
          for (const id of (el.getAttribute('data-clip-ids') || '').split(' ')) {
            const hit = laneClipLookupRef.current.get(id);
            if (!hit) continue;
            const x0 = track.left + (hit.clip.timeline_start / timelineDuration) * track.width;
            const x1 = track.left + (hit.clip.timeline_end / timelineDuration) * track.width;
            if (x1 >= left && x0 <= right) clipIds.push(id);
          }
        });
      }
      document.querySelectorAll('[data-annotation-id]').forEach((el) => {
        if (intersects(el)) { const id = el.getAttribute('data-annotation-id'); if (id) annIds.push(id); }
      });
      // 鍵を掛けた段のクリップは選ばない
      const lockedNow = isLockedClipRef.current;
      for (let i = clipIds.length - 1; i >= 0; i -= 1) if (lockedNow(clipIds[i])) clipIds.splice(i, 1);
      if (clipIds.length > 0 || annIds.length > 0) {
        setSelectedSequenceClipIds(clipIds);
        setSelectedSequenceClipId(clipIds.length ? clipIds[clipIds.length - 1] : null);
        setSelectedIds(annIds);
        setSelectedId(annIds.length ? annIds[annIds.length - 1] : null);
      }
    };
    window.addEventListener('pointermove', move);
    window.addEventListener('pointerup', up);
    window.addEventListener('pointercancel', up);
    return () => {
      window.removeEventListener('pointermove', move);
      window.removeEventListener('pointerup', up);
      window.removeEventListener('pointercancel', up);
    };
  }, [marqueeActive]);

  // 端で流す（2026-11-25 本人「クリップ掴んだ状態でタイムラインの左右端に移動したら左右に移動できるようにしろ」）:
  // クリップ・モザイク・書きかけの枠を引きずる・端を伸ばす・囲んで選ぶ間、カーソルがタイムラインの左右（上下）の
  // 端に近づくほど速く流す（Premiere・DaVinci と同じ）。流した後は同じ位置の pointermove をもう一度送り、
  // つかんだ物を流れた先へ付いてこさせる（引きずった量には dragScrollDx が流れた分を足す）。
  const anyTimelineDrag = !!sequenceClipDrag || !!timelineDrag || !!pendingTimelineDrag || marqueeActive;
  useEffect(() => {
    if (!anyTimelineDrag) return;
    const sc = timelineScrollRef.current;
    if (!sc) return;
    dragScrollBaseRef.current = { left: sc.scrollLeft, top: sc.scrollTop };
    let last: { x: number; y: number; ctrl: boolean; meta: boolean; alt: boolean; shift: boolean; buttons: number } | null = null;
    const onMove = (event: PointerEvent) => {
      if (!event.isTrusted) return;
      last = { x: event.clientX, y: event.clientY, ctrl: event.ctrlKey, meta: event.metaKey, alt: event.altKey, shift: event.shiftKey, buttons: event.buttons };
    };
    window.addEventListener('pointermove', onMove, true);
    const speed = (into: number, zone: number) => Math.min(60, 3 + (into / zone) * 30 + Math.max(0, into - zone) * 0.5);
    let raf = 0;
    const loop = () => {
      raf = requestAnimationFrame(loop);
      if (!last) return;
      const r = sc.getBoundingClientRect();
      const labelRight = laneLabelColRef.current?.getBoundingClientRect().right;
      const left = labelRight && labelRight > r.left && labelRight < r.right ? labelRight : r.left;
      const ZX = Math.min(56, Math.max(24, (r.right - left) * 0.08));
      const ZY = Math.min(40, Math.max(16, r.height * 0.12));
      let vx = 0;
      let vy = 0;
      if (last.x > r.right - ZX) vx = speed(last.x - (r.right - ZX), ZX);
      else if (last.x < left + ZX) vx = -speed(left + ZX - last.x, ZX);
      if (last.y > r.bottom - ZY) vy = speed(last.y - (r.bottom - ZY), ZY) * 0.5;
      // 上は貼り付いた目盛りの下から（目盛りの分だけ下げて測る）
      else if (last.y < r.top + 30 + ZY) vy = -speed(r.top + 30 + ZY - last.y, ZY) * 0.5;
      if (!vx && !vy) return;
      const bx = sc.scrollLeft;
      const by = sc.scrollTop;
      if (vx) sc.scrollLeft = clamp(bx + vx, 0, Math.max(0, sc.scrollWidth - sc.clientWidth));
      if (vy) sc.scrollTop = clamp(by + vy, 0, Math.max(0, sc.scrollHeight - sc.clientHeight));
      const dx = sc.scrollLeft - bx;
      const dy = sc.scrollTop - by;
      if (!dx && !dy) return;
      // 囲んで選ぶ枠は画面の座標で持っているので、始めの角を中身と一緒に動かす
      if (marqueeStartRef.current) {
        marqueeStartRef.current = { x: marqueeStartRef.current.x - dx, y: marqueeStartRef.current.y - dy };
        setMarquee((m) => (m ? { ...m, x0: m.x0 - dx, y0: m.y0 - dy } : m));
      }
      window.dispatchEvent(new PointerEvent('pointermove', {
        clientX: last.x, clientY: last.y, ctrlKey: last.ctrl, metaKey: last.meta, altKey: last.alt, shiftKey: last.shift,
        buttons: last.buttons, bubbles: true, pointerType: 'mouse',
      }));
    };
    raf = requestAnimationFrame(loop);
    return () => {
      cancelAnimationFrame(raf);
      window.removeEventListener('pointermove', onMove, true);
      dragScrollBaseRef.current = null;
    };
  }, [anyTimelineDrag]);

  // 右の調整欄は、選んだ物・書きかけの指示・制作中の知らせがある時だけ出す（空の欄を常に置かない）
  const showInspector = !!sidePanelTop || !!pendingAnnotation || !!selected || !!selectedSequenceClip;

  // タイムラインの段とクリップ。再生位置（currentTime）が変わっても作り直さない。
  // 押した時の処理は laneFns から最新の物を呼ぶので、ここは見た目の中身が変わった時だけ描き直す。
  // メインの段の何もない所を右クリック: 隙間なら「この隙間を詰める」、どこでも「隙間を全部詰める」
  const openGapMenu = (event: React.MouseEvent, lane: { zone: string; layer: number }) => {
    if (lane.zone !== 'visual' || lane.layer !== mainLayer || !editSequence) return;
    event.preventDefault();
    if (rightDragRef.current) return;
    const t = dropTimeFromEvent(event.clientX);
    if (t === null) return;
    const gap = mainGapAt(editSequence, t, clipLanes, mainLayer);
    setGapMenu({ x: event.clientX, y: event.clientY, gap: gap || [-1, -1] });
  };
  const laneFns = useRef({ handleTimelinePointerDown, handleLaneDragOver, handleLaneDrop, startTimelineDrag, selectAnnotation, seekTimeline, startSequenceClipDrag, selectSequenceClip, startPendingTimelineDrag, openGapMenu });
  laneFns.current = { handleTimelinePointerDown, handleLaneDragOver, handleLaneDrop, startTimelineDrag, selectAnnotation, seekTimeline, startSequenceClipDrag, selectSequenceClip, startPendingTimelineDrag, openGapMenu };
  // 画面が0.25秒以上止まったら、直前に何をしていたかと一緒に記録する（本人の画面の「固まる」を後から直せるように）
  const freezeCtxRef = useRef({ clips: 0, zoom: 1, playing: false });
  freezeCtxRef.current = { clips: allSequenceClips.length, zoom: timelineZoom, playing };
  useEffect(() => {
    if (typeof PerformanceObserver === 'undefined') return;
    let lastAction = 'none';
    let lastAt = 0;
    let lastSent = 0;
    const note = (e: Event) => {
      const t = e.target as HTMLElement | null;
      const el = t?.closest?.('[data-clip-id],[data-clip-group],[data-annotation-id],[data-timeline-ruler],button,input,textarea,canvas,[role="separator"]') as HTMLElement | null;
      const what = el?.dataset?.clipId || el?.hasAttribute?.('data-clip-group') ? 'clip' : el?.dataset?.annotationId ? 'annotation' : el?.hasAttribute?.('data-timeline-ruler') ? 'ruler'
        : el ? `${el.tagName.toLowerCase()}:${(el.getAttribute('aria-label') || el.getAttribute('title') || el.textContent || '').trim().slice(0, 24)}` : (t?.tagName || '').toLowerCase();
      lastAction = `${e.type}:${what}`;
      lastAt = performance.now();
    };
    window.addEventListener('pointerdown', note, true);
    window.addEventListener('keydown', note, true);
    window.addEventListener('wheel', note, { capture: true, passive: true });
    const obs = new PerformanceObserver((list) => {
      for (const entry of list.getEntries()) {
        if (entry.duration < 250) continue;
        const now = performance.now();
        if (now - lastSent < 5000) continue;
        lastSent = now;
        const mem = (performance as unknown as { memory?: { usedJSHeapSize: number } }).memory;
        perfLog({
          surface: 'web',
          event: 'editor-freeze',
          ms: Math.round(entry.duration),
          room_id: roomId || null,
          extra: {
            ...freezeCtxRef.current,
            content_id: contentId || null,
            last_action: lastAction,
            since_action_ms: Math.round(entry.startTime - lastAt),
            heap_mb: mem ? Math.round(mem.usedJSHeapSize / 1048576) : null,
            dom: document.getElementsByTagName('*').length,
          },
        });
      }
    });
    try { obs.observe({ type: 'longtask', buffered: false }); } catch { /* unsupported */ }
    return () => {
      obs.disconnect();
      window.removeEventListener('pointerdown', note, true);
      window.removeEventListener('keydown', note, true);
      window.removeEventListener('wheel', note, true);
    };
  }, [roomId, contentId]);

  // 本人の端末での体感（飛んでから絵が出るまで・再生が流れ出すまで・操作の反応・止めた処理の名前）を1分ごとに送る
  useEffect(() => startEditorFeel(() => ({ room_id: roomId || null, content_id: contentId || null, ...freezeCtxRef.current })), [roomId, contentId]);

  // クリップの押した時の処理（ClipBox は memo なので ref から最新を呼ぶ）
  const laneClipLookup = useMemo(() => {
    const m = new Map<string, { clip: SequenceClip; itemType: string }>();
    for (const lane of timelineLanes) for (const it of lane.items) if (it.clip) m.set(it.clip.id, { clip: it.clip, itemType: it.itemType });
    return m;
  }, [timelineLanes]);
  const laneClipLookupRef = useRef(laneClipLookup);
  laneClipLookupRef.current = laneClipLookup;
  const clipFns = useRef<ClipBoxFns>({ startDrag: () => {}, openMenu: () => {}, focusClip: () => {}, setVolume: () => {}, resolveComment: () => {} });
  clipFns.current = {
    resolveComment: (id) => resolveClipComments(id),
    startDrag: (event, id, mode) => {
      const hit = laneClipLookup.get(id);
      if (hit) startSequenceClipDrag(event, hit.clip, mode);
    },
    openMenu: (event, id) => {
      event.preventDefault();
      // A right-DRAG is a range-select (marquee) — don't open the menu.
      if (rightDragRef.current) return;
      const hit = laneClipLookup.get(id);
      if (!hit) return;
      // 右クリックしたクリップが選択に入っていなければ、そのクリップだけを選ぶ（メニューはそれに効く）
      if (!selectedSequenceClipIds.includes(id)) selectSequenceClip(id);
      setClipMenu({ x: event.clientX, y: event.clientY, clip: hit.clip });
    },
    focusClip: (id) => {
      const hit = laneClipLookup.get(id);
      selectSequenceClip(id);
      if (hit) seekTimeline(hit.clip.timeline_start);
    },
    setVolume: (id, volume) => {
      updateSequenceClip(id, { volume: Math.round(Math.max(0, Math.min(2, volume)) * 100) / 100 });
    },
  };
  // 見えている範囲（と左右に1画面ずつ）のクリップだけ描く。半画面ぶん動くまで描き直さない。
  const [viewWin, setViewWin] = useState<[number, number]>([0, Number.POSITIVE_INFINITY]);
  const [trackPx, setTrackPx] = useState(0);
  useEffect(() => {
    const sc = timelineScrollRef.current;
    const tr = timelineRef.current;
    if (!sc || !tr || !timelineDuration) return;
    let raf = 0;
    const update = () => {
      raf = 0;
      const tb = tr.getBoundingClientRect();
      const sb = sc.getBoundingClientRect();
      if (!tb.width) return;
      setTrackPx((p) => (Math.abs(p - tb.width) > 1 ? tb.width : p));
      const pxPerSec = tb.width / timelineDuration;
      const l = (sb.left - tb.left) / pxPerSec;
      const r = (sb.right - tb.left) / pxPerSec;
      const span = Math.max(1, r - l);
      const chunk = span / 2;
      const a = Math.floor((l - span) / chunk) * chunk;
      const b = Math.ceil((r + span) / chunk) * chunk;
      setViewWin((p) => (p[0] === a && p[1] === b ? p : [a, b]));
    };
    const kick = () => { if (!raf) raf = requestAnimationFrame(update); };
    update();
    sc.addEventListener('scroll', kick, { passive: true });
    const ro = new ResizeObserver(kick);
    ro.observe(tr);
    ro.observe(sc);
    return () => { sc.removeEventListener('scroll', kick); ro.disconnect(); if (raf) cancelAnimationFrame(raf); };
  }, [timelineDuration, timelineZoom]);
  const selectedClipSet = useMemo(() => new Set(selectedSequenceClipIds), [selectedSequenceClipIds]);
  const pxPerSec = trackPx > 0 && timelineDuration ? trackPx / timelineDuration : 0;
  const lanesView = useMemo(() => (
    timelineLanes.map((lane, laneIndex) => {
                        const zoneChanged = laneIndex > 0 && timelineLanes[laneIndex - 1].zone !== lane.zone;
                        const showPending =
                          !!pendingAnnotation &&
                          lane.zone === trackForIntent(pendingAnnotation.intent) &&
                          timelineLanes.findIndex((l) => l.zone === lane.zone) === laneIndex;
                        return (
                          <div
                            key={lane.key}
                            className={`relative w-full overflow-hidden rounded border ${
                              lane.zone === 'audio' ? 'border-border/60 bg-background' : 'border-white/10 bg-neutral-900'
                            }`}
                            style={{ height: lane.height, marginTop: laneIndex === 0 ? 0 : zoneChanged ? 14 : 4 }}
                            onPointerDown={(event) => {
                              if (event.target === event.currentTarget) laneFns.current.handleTimelinePointerDown(event);
                            }}
                            onPointerUp={() => setTimelineDrag(null)}
                            onPointerCancel={() => setTimelineDrag(null)}
                            onDragOver={(event) => laneFns.current.handleLaneDragOver(event, lane)}
                            onDrop={(event) => laneFns.current.handleLaneDrop(event, lane)}
                            onContextMenu={(event) => {
                              if (event.target !== event.currentTarget) return;
                              laneFns.current.openGapMenu(event, lane);
                            }}
                          >
                            {rippleMarker !== null && lane.zone === 'visual' && lane.layer === mainLayer && timelineDuration ? (
                              <div
                                data-ripple-marker
                                className="pointer-events-none absolute top-0 bottom-0 z-20 w-[3px] -translate-x-1/2 bg-yellow-300 shadow-[0_0_6px_rgba(253,224,71,0.9)]"
                                style={{ left: `${(rippleMarker / timelineDuration) * 100}%` }}
                              />
                            ) : null}
                            <div className="pointer-events-none absolute inset-0 bg-[repeating-linear-gradient(90deg,rgba(127,127,127,0.12)_0,rgba(127,127,127,0.12)_1px,transparent_1px,transparent_48px)]" />
                            {/* 段の頭で切った段は、クリップの上に薄い幕をかけて分かるようにする（押す・動かすはそのままできる） */}
                            {lockedLanes.has(lane.key) ? (
                              <div data-lane-locked className="pointer-events-none absolute inset-0 z-[16] border border-amber-400/50 bg-[repeating-linear-gradient(45deg,transparent_0,transparent_7px,rgba(245,158,11,0.16)_7px,rgba(245,158,11,0.16)_9px)]" />
                            ) : null}
                            {laneSwitchedOff(laneSwitches, lane.key) ? (
                              <div data-lane-off className="pointer-events-none absolute inset-0 z-[15] bg-background/55 bg-[repeating-linear-gradient(135deg,transparent_0,transparent_6px,rgba(127,127,127,0.18)_6px,rgba(127,127,127,0.18)_8px)]" />
                            ) : null}
                            {dropPreview && dropPreview.zone === lane.zone && dropPreview.layer === lane.layer && timelineDuration ? (
                              <div
                                className="pointer-events-none absolute top-0.5 bottom-0.5 z-10 rounded border-2 border-dashed border-sky-300 bg-sky-400/25"
                                style={{
                                  left: `${(dropPreview.start / timelineDuration) * 100}%`,
                                  width: `${Math.max(0.8, (dropPreview.len / timelineDuration) * 100)}%`,
                                }}
                              >
                                <span className="px-1 text-[9px] text-sky-100">ここに追加</span>
                              </div>
                            ) : null}
                            {groupLaneItems(lane.items.filter((item) => {
                              if (item.end >= viewWin[0] && item.start <= viewWin[1]) return true;
                              return !!(item.clip && selectedClipSet.has(item.clip.id)) || !!(item.annotation && selectedIds.includes(item.annotation.id));
                            }), pxPerSec, (item) => !!item.clip && !selectedClipSet.has(item.clip.id) && !highlightedClipIds.has(item.clip.id)
                              && !danTouch.ids.includes(item.clip.id) && !danTouch.appear.includes(item.clip.id) && !danTouch.vanish.includes(item.clip.id),
                            (item) => laneItemKind(item, item.clip?.asset_id ? sequenceAssetMap.get(item.clip.asset_id) : null)).map((entry) => {
                              if ('group' in entry) {
                                const g = entry.group;
                                const look = CLIP_KIND_STYLE[g.kind];
                                const ids = g.items.map((it) => it.clip!.id);
                                // この並びのうち、押した所にあるクリップ（無ければ一番近いもの）
                                const pick = (event: React.MouseEvent) => {
                                  const r = (event.currentTarget as HTMLElement).getBoundingClientRect();
                                  const t = g.start + ((event.clientX - r.left) / Math.max(1, r.width)) * (g.end - g.start);
                                  let best = g.items[0];
                                  let bestD = Number.POSITIVE_INFINITY;
                                  for (const it of g.items) {
                                    const d = t < it.start ? it.start - t : t > it.end ? t - it.end : 0;
                                    if (d < bestD) { bestD = d; best = it; }
                                  }
                                  return best.clip!.id;
                                };
                                return (
                                  <div
                                    key={`g:${g.items[0].key}`}
                                    data-clip-group
                                    data-clip-ids={ids.join(' ')}
                                    data-clip-kind={g.kind}
                                    className={`absolute cursor-grab rounded border border-white/30 ${look.cls}`}
                                    style={{
                                      left: `${(g.start / timelineDuration) * 100}%`,
                                      width: `${((g.end - g.start) / timelineDuration) * 100}%`,
                                      minWidth: '3px',
                                      top: 3,
                                      bottom: 3,
                                    }}
                                    title={`${look.name} ${ids.length}個（${fmtTime(g.start)}-${fmtTime(g.end)}）／拡大すると1つずつ見えます`}
                                    onPointerDown={(event) => clipFns.current.startDrag(event, pick(event), 'move')}
                                    onDoubleClick={(event) => { event.stopPropagation(); clipFns.current.focusClip(pick(event)); }}
                                    onContextMenu={(event) => clipFns.current.openMenu(event, pick(event))}
                                  />
                                );
                              }
                              const item = entry.item;
                              const left = timelineDuration ? (item.start / timelineDuration) * 100 : 0;
                              // accurate width (% of timeline); a pixel minWidth keeps short clips
                              // clickable WITHOUT the old 0.8%-of-timeline floor that, on a long
                              // timeline, drew short clips seconds-wide and overlapped neighbours.
                              const width = timelineDuration ? ((item.end - item.start) / timelineDuration) * 100 : 1;
                              if (item.kind === 'annotation' && item.annotation) {
                                const a = item.annotation;
                                const ijob = instrJobOf(a, instrJobs);
                                const jobLook = !ijob || selectedIds.includes(a.id) ? ''
                                  : ijob.active ? ' ring-2 ring-amber-300 animate-pulse'
                                    : ijob.state === 'completed' ? ' !border-emerald-300 !bg-emerald-600/60 !text-white' : ' !border-red-300 !bg-red-600/60 !text-white';
                                return (
                                  <div
                                    key={item.key}
                                    data-annotation-id={a.id}
                                    data-instr-state={ijob ? (ijob.active ? 'active' : ijob.state) : undefined}
                                    className={`absolute top-1 flex h-[calc(100%-8px)] cursor-grab items-center overflow-hidden rounded border text-[10px] shadow-sm active:cursor-grabbing ${laneColor(a.intent, selectedIds.includes(a.id))}${jobLook}`}
                                    style={{ left: `${left}%`, width: `${width}%`, minWidth: '3px' }}
                                    onPointerDown={(event) => laneFns.current.startTimelineDrag(event, a, 'move')}
                                    onDoubleClick={() => {
                                      laneFns.current.selectAnnotation(a.id);
                                      laneFns.current.seekTimeline(a.start);
                                    }}
                                    title={`${a.intent}: ${fmtTime(a.start)} - ${fmtTime(a.end)} ${a.note || ''}`}
                                  >
                                    <button
                                      type="button"
                                      className="h-full w-2 cursor-ew-resize bg-black/25"
                                      onPointerDown={(event) => laneFns.current.startTimelineDrag(event, a, 'start')}
                                      aria-label="Resize start"
                                    />
                                    <span className="min-w-0 flex-1 truncate px-1">
                                      {ijob ? <b className="mr-1">{instrBadge(ijob) === '済み' ? '✓' : instrBadge(ijob)}</b> : null}
                                      {a.intent === 'comment' ? ({ marker: 'ピン', freehand: 'ペン', rect: '枠', clip: 'コメント' } as Record<string, string>)[a.kind] || '指示' : itemTypeBadge(item.itemType)}
                                      {a.note && a.intent !== 'blur' ? `：${a.note}` : ''}
                                    </span>
                                    {a.note ? (
                                      <button
                                        type="button"
                                        className="h-full shrink-0 px-1 text-[9px] hover:bg-black/25"
                                        title="メモを読む"
                                        aria-label="メモ"
                                        onPointerDown={(event) => event.stopPropagation()}
                                        onClick={(event) => {
                                          event.stopPropagation();
                                          setOpenNoteKey((cur) => (cur === a.note ? null : a.note || null));
                                        }}
                                      >
                                        ▼
                                      </button>
                                    ) : null}
                                    <button
                                      type="button"
                                      className="h-full w-2 cursor-ew-resize bg-black/25"
                                      onPointerDown={(event) => laneFns.current.startTimelineDrag(event, a, 'end')}
                                      aria-label="Resize end"
                                    />
                                  </div>
                                );
                              }
                              const clip = item.clip;
                              if (!clip) return null;
                              const clipAsset = clip.asset_id ? sequenceAssetMap.get(clip.asset_id) : null;
                              const selected = selectedClipSet.has(clip.id);
                              const linkedSelected = !selected && highlightedClipIds.has(clip.id);
                              const isVideo = item.itemType === 'video';
                              const rawName = clipAsset?.label || '';
                              const assetName = /^([a-zA-Z]:)?[\\/]/.test(rawName) ? rawName.split(/[\\/]/).pop() || '' : rawName;
                              const isScene = isSceneClip(clip);
                              const labelText = isScene ? clip.label || '場面' :
                                item.itemType === 'caption'
                                  ? clip.text || 'テロップ'
                                  : item.itemType === 'audio'
                                    ? (assetName || clip.label || audioRoleLabel(clip.role))
                                    : item.itemType === 'effect' && isRegionEffect(clip)
                                      ? clip.label || regionLabel(clip)
                                      : clip.label || assetName || '素材';
                              const isImage = isVideo && ((clip as { kind?: string }).kind === 'image' || clipAsset?.kind === 'image');
                              const kind: ClipKind = laneItemKind(item, clipAsset);
                              const badge = CLIP_KIND_STYLE[kind].name;
                              const srcStart = Number(clip.source_start || 0);
                              const srcEnd = clip.source_end != null ? Number(clip.source_end) : srcStart + (clip.timeline_end - clip.timeline_start);
                              // 絵: 動画はクリップが使っている所の絵、画像はその画像（サーバーが小さくして返す）
                              const thumbBase = clipAsset?.thumb_base || null;
                              const thumb = !isVideo || isScene ? undefined
                                : isImage ? thumbBase || clipAsset?.thumbnail_url || undefined
                                  : clipAsset?.filmstrip_base ? undefined : clipAsset?.thumbnail_url || undefined;
                              // 動画は、使っている所を含む1分の絵の帯（1分に1回の読み込みを、その1分のクリップ全部で使う）
                              const stripSec = Math.max(0, srcStart + 0.5);
                              const strip = isVideo && !isScene && !isImage && clipAsset?.filmstrip_base
                                ? `${clipAsset.filmstrip_base}&m=${Math.floor(stripSec / 60)}` : undefined;
                              const stripIndex = Math.floor((stripSec % 60) / 2);
                              // 画面での幅は段々に丸める（ズームを1段動かすたびに全部のクリップを描き直さない）
                              const rawWidthPx = trackPx > 0 ? (width / 100) * trackPx : 200;
                              const widthPx = trackPx > 0 ? quantizeWidthPx(rawWidthPx) : 200;
                              return (
                                <ClipBox
                                  key={item.key}
                                  clipId={clip.id}
                                  callNumber={callClipNumbers.get(clip.id)}
                                  left={left}
                                  width={width}
                                  widthPx={widthPx}
                                  kind={kind}
                                  label={labelText}
                                  thumb={thumb}
                                  strip={strip}
                                  stripIndex={stripIndex}
                                  peaksUrl={item.itemType === 'audio' ? clipAsset?.peaks_url || undefined : undefined}
                                  sourceStart={srcStart}
                                  sourceEnd={srcEnd}
                                  volume={clip.volume ?? 1}
                                  narrow={kind !== 'caption' && !selected && trackPx > 0 && rawWidthPx < 28}
                                  selected={selected}
                                  linkedSelected={linkedSelected}
                                  touch={danTouch.ids.includes(clip.id)}
                                  appear={danTouch.appear.includes(clip.id)}
                                  vanish={danTouch.vanish.includes(clip.id)}
                                  comment={clipCommentState.get(clip.id)}
                                  title={`${badge}: ${labelText} / ${fmtTime(clip.timeline_start)}-${fmtTime(clip.timeline_end)}${isVideo && clip.asset_id ? ' ／ 右クリックで再生位置を静止画に' : ''}`}
                                  fns={clipFns}
                                />
                              );
                            })}
                            {showPending && pendingAnnotation ? (
                              <div
                                className="absolute top-1 flex h-[calc(100%-8px)] cursor-grab items-center overflow-hidden rounded border border-orange-300 bg-orange-400/65 text-[10px] text-black active:cursor-grabbing"
                                style={{
                                  left: `${timelineDuration ? (pendingAnnotation.start / timelineDuration) * 100 : 0}%`,
                                  width: `${timelineDuration ? Math.max(0.8, (((pendingAnnotation.end ?? pendingAnnotation.start + 0.2) - pendingAnnotation.start) / timelineDuration) * 100) : 1}%`,
                                }}
                                onPointerDown={(event) => laneFns.current.startPendingTimelineDrag(event, 'move')}
                              >
                                <button
                                  type="button"
                                  className="h-full w-2 cursor-ew-resize bg-black/25"
                                  onPointerDown={(event) => laneFns.current.startPendingTimelineDrag(event, 'start')}
                                  aria-label="Resize pending start"
                                />
                                <span className="min-w-0 flex-1 truncate px-1">未確定</span>
                                <button
                                  type="button"
                                  className="h-full w-2 cursor-ew-resize bg-black/25"
                                  onPointerDown={(event) => laneFns.current.startPendingTimelineDrag(event, 'end')}
                                  aria-label="Resize pending end"
                                />
                              </div>
                            ) : null}
                          </div>
                        );
                      })
  ), [callClipNumbers, timelineLanes, pendingAnnotation, dropPreview, timelineDuration, selectedIds, sequenceAssetMap, selectedClipSet, highlightedClipIds, danTouch, viewWin, trackPx, pxPerSec, instrJobs, laneSwitches, rippleMarker, mainLayer, lockedLanes]);


  // ── スマホの形（2026-11-17 本人「縦持ちは横幅いっぱい・YouTube やショート動画の感覚で左右に動かして移動・
  //    チャットはタイムラインと入れ替え・横持ちでも同じように」）──
  const phoneScrub = useMemo(() => createPhoneScrub(), []);
  const [phoneVp, setPhoneVp] = useState({ w: 412, h: 915 });
  const [phoneChatOpen, setPhoneChatOpen] = useState(false);
  const [phoneMenuOpen, setPhoneMenuOpen] = useState(false);
  const [phoneControls, setPhoneControls] = useState(true);
  const [phoneRateOpen, setPhoneRateOpen] = useState(false);
  // つまみを動かしている途中の速さ（まだ再生には使っていない数字）
  const [phoneRateDraft, setPhoneRateDraft] = useState<number | null>(null);
  const phoneRateDraftRef = useRef<number | null>(null);
  const phoneRateTimerRef = useRef<number | null>(null);
  const phoneCommitRate = useCallback((r: number) => {
    if (phoneRateTimerRef.current) { window.clearTimeout(phoneRateTimerRef.current); phoneRateTimerRef.current = null; }
    phoneRateDraftRef.current = null;
    setPhoneRateDraft(null);
    setPlayRate(roundRate(r));
  }, []);
  const phoneCommitDraft = useCallback(() => {
    const d = phoneRateDraftRef.current;
    if (d != null) phoneCommitRate(d);
  }, [phoneCommitRate]);
  const phoneDraftRate = useCallback((r: number) => {
    const v = roundRate(r);
    phoneRateDraftRef.current = v;
    setPhoneRateDraft(v);
    if (phoneRateTimerRef.current) window.clearTimeout(phoneRateTimerRef.current);
    phoneRateTimerRef.current = window.setTimeout(() => { phoneRateTimerRef.current = null; phoneCommitDraft(); }, 200);
  }, [phoneCommitDraft]);
  useEffect(() => () => { if (phoneRateTimerRef.current) window.clearTimeout(phoneRateTimerRef.current); }, []);
  // 速さのボタンを長押しして、そのまま左右に指を動かすと ×1〜×5 を0.1刻みで変える（別のつまみは出さない）。
  // 押してすぐ離すと今までどおり速さの札が開く（2026-11-19 本人「タップで別のスライダーが立ち上がるんじゃなくて
  // 長押しでスライドできるように。タップでも変更はできるまま」）。
  const [phoneRateSliding, setPhoneRateSliding] = useState(false);
  const rateHoldRef = useRef<{ id: number; x: number; base: number; timer: number | null; sliding: boolean; moved: boolean } | null>(null);
  const rateSuppressClickRef = useRef(false);
  const onRatePointerDown = useCallback((e: React.PointerEvent<HTMLButtonElement>) => {
    if (e.pointerType === 'mouse' && e.button !== 0) return;
    const el = e.currentTarget;
    try { el.setPointerCapture(e.pointerId); } catch { /* 古い端末 */ }
    const hold = { id: e.pointerId, x: e.clientX, base: playRate, timer: null as number | null, sliding: false, moved: false };
    hold.timer = window.setTimeout(() => {
      hold.timer = null;
      if (rateHoldRef.current !== hold || hold.moved) return;
      hold.sliding = true;
      hold.base = phoneRateDraftRef.current ?? hold.base;
      setPhoneRateSliding(true);
      setPhoneRateOpen(false);
      setPhoneControls(true);
      try { navigator.vibrate?.(12); } catch { /* 振動なし */ }
    }, RATE_HOLD_MS);
    rateHoldRef.current = hold;
  }, [playRate]);
  const onRatePointerMove = useCallback((e: React.PointerEvent<HTMLButtonElement>) => {
    const hold = rateHoldRef.current;
    if (!hold || hold.id !== e.pointerId) return;
    const dx = e.clientX - hold.x;
    if (!hold.sliding) {
      // 長押しになる前に大きく動いたら、ただの指のずれ（長押しにしない）
      if (Math.abs(dx) > 14) { hold.moved = true; if (hold.timer) { window.clearTimeout(hold.timer); hold.timer = null; } }
      return;
    }
    e.preventDefault();
    phoneDraftRate(hold.base + (dx / RATE_SLIDE_PX) * 0.1);
  }, [phoneDraftRate]);
  const endRateHold = useCallback((e: React.PointerEvent<HTMLButtonElement>) => {
    const hold = rateHoldRef.current;
    if (!hold || hold.id !== e.pointerId) return;
    if (hold.timer) window.clearTimeout(hold.timer);
    rateHoldRef.current = null;
    if (hold.sliding) {
      rateSuppressClickRef.current = true;
      window.setTimeout(() => { rateSuppressClickRef.current = false; }, 400);
      setPhoneRateSliding(false);
      phoneCommitDraft();
      setPhoneControls(true);
    }
  }, [phoneCommitDraft]);
  useEffect(() => {
    if (!compact) return;
    const read = () => setPhoneVp({ w: window.innerWidth, h: window.innerHeight });
    read();
    window.addEventListener('resize', read);
    window.addEventListener('orientationchange', read);
    return () => {
      window.removeEventListener('resize', read);
      window.removeEventListener('orientationchange', read);
    };
  }, [compact]);
  const phoneLandscape = compact && phoneVp.w > phoneVp.h;
  // 再生中は、押してから3秒で映像の上のボタンを隠す（縦も横も YouTube と同じ。止めている間は出したまま）
  useEffect(() => {
    if (!compact || !phoneControls || !playing || phoneMenuOpen || phoneRateOpen || phoneRateSliding || (phoneLandscape && phoneChatOpen)) return;
    const id = window.setTimeout(() => setPhoneControls(false), 3000);
    return () => window.clearTimeout(id);
  }, [compact, phoneLandscape, phoneControls, playing, phoneChatOpen, phoneMenuOpen, phoneRateOpen, phoneRateSliding]);
  useEffect(() => { if (!phoneControls) setPhoneRateOpen(false); }, [phoneControls]);
  // ブラウザで開いた時は、触った所で全画面にする（Chrome の住所の欄・タブの帯の分だけ狭くなるため。
  // 2026-11-17 本人）。全画面は人が触った時にしか入れないので、指を離した時に入れる。
  // Android では全画面の時に画面の端からなぞると「戻る」になって全画面が解ける（帯を左右に送る時に起きやすい）。
  // なので解けた後も、次に触った時にまた入れる。本人が映像の右下のボタンで全画面をやめた時だけ、もう入れない
  // （同じボタンでまた全画面に戻せる）。アプリの中（?phone=1）は元から全面なので何もしない。
  const [phoneFull, setPhoneFull] = useState(false);
  const phoneFullOff = useRef(false);
  const phoneCanFull = useMemo(() => {
    if (!compact || typeof document === 'undefined') return false;
    const inApp = new URLSearchParams(window.location.search).get('phone') === '1' || !!(window as unknown as { ReactNativeWebView?: unknown }).ReactNativeWebView;
    const standalone = window.matchMedia?.('(display-mode: standalone)').matches || window.matchMedia?.('(display-mode: fullscreen)').matches;
    return !inApp && !standalone && !!document.fullscreenEnabled;
  }, [compact]);
  const phoneToggleFull = useCallback(() => {
    if (document.fullscreenElement) {
      phoneFullOff.current = true;
      document.exitFullscreen?.().catch(() => {});
      return;
    }
    phoneFullOff.current = false;
    document.documentElement.requestFullscreen?.({ navigationUI: 'hide' } as FullscreenOptions).catch(() => {});
  }, []);
  useEffect(() => {
    if (!phoneCanFull) return;
    const sync = () => setPhoneFull(!!document.fullscreenElement);
    sync();
    document.addEventListener('fullscreenchange', sync);
    let busy = false;
    const tryFull = (ev: Event) => {
      if (phoneFullOff.current || busy || document.fullscreenElement) return;
      // 全画面のボタンそのものを押した時は、ボタンの方に任せる
      if ((ev.target as Element | null)?.closest?.('[data-phone-full]')) return;
      const req = document.documentElement.requestFullscreen?.({ navigationUI: 'hide' } as FullscreenOptions);
      if (!req) return;
      busy = true;
      req.catch(() => {}).finally(() => { busy = false; });
    };
    const evs = ['pointerup', 'click'] as const;
    for (const e of evs) window.addEventListener(e, tryFull, true);
    return () => {
      document.removeEventListener('fullscreenchange', sync);
      for (const e of evs) window.removeEventListener(e, tryFull, true);
    };
  }, [phoneCanFull]);
  const phoneLanes = useMemo<PhoneLane[]>(() => {
    if (!compact) return [];
    const out: PhoneLane[] = [];
    for (const lane of timelineLanes) {
      if (!lane.items.length) continue;
      const items = lane.items
        .map((it) => {
          const kind = (it.clip as { kind?: string } | undefined)?.kind;
          const color = it.kind === 'annotation' ? '#f97316'
            : it.itemType === 'audio' ? '#22c55e'
              : it.itemType === 'caption' ? '#a855f7'
                : it.itemType === 'effect' ? '#f59e0b'
                  : kind === 'image' ? '#14b8a6' : '#3b82f6';
          // 絵: PC のタイムラインと同じ（動画はクリップが使っている所の1分の絵の帯の1コマ、画像はその画像）
          let img: string | undefined;
          let frame: number | undefined;
          let strip: { base: string; ss: number; se: number } | undefined;
          const clip = it.clip;
          if (clip && it.itemType === 'video' && !isSceneClip(clip)) {
            const asset = clip.asset_id ? sequenceAssetMap.get(clip.asset_id) : null;
            const isImg = kind === 'image' || asset?.kind === 'image';
            if (isImg) img = asset?.thumb_base || asset?.thumbnail_url || undefined;
            else if (asset?.filmstrip_base) {
              const sec = Math.max(0, Number(clip.source_start || 0) + 0.5);
              img = `${asset.filmstrip_base}&m=${Math.floor(sec / 60)}`;
              frame = Math.floor((sec % 60) / 2);
              const ss = Number(clip.source_start || 0);
              const se = clip.source_end != null ? Number(clip.source_end) : ss + ((Number(it.end) || 0) - (Number(it.start) || 0));
              strip = { base: asset.filmstrip_base, ss, se };
            } else img = asset?.thumbnail_url || undefined;
          }
          return { s: Number(it.start) || 0, e: Number(it.end) || 0, color, img, frame, strip };
        })
        .sort((a, b) => a.s - b.s);
      const maxLen = items.reduce((m, it) => Math.max(m, it.e - it.s), 0);
      out.push({ key: lane.key, zone: lane.zone, items, maxLen });
    }
    return out;
  }, [compact, timelineLanes, sequenceAssetMap]);
  const phoneSetPlaying = useCallback((p: boolean) => { setPlaying(p); }, []);
  const phonePrimeScale = useRef(false);
  useEffect(() => {
    // 最初は画面の幅に約20秒が映る細かさ（短い作品は全体が映る）
    if (!compact || phonePrimeScale.current || !(contentDuration > 0)) return;
    phonePrimeScale.current = true;
    const span = Math.min(20, contentDuration);
    phoneScrub.pps = Math.max(1, (phoneVp.w || 412) / Math.max(2, span));
  }, [compact, contentDuration, phoneScrub, phoneVp.w]);

  // 映像の部分（PC とスマホの両方の形で同じ物を使う）
  const stageNode = (
    <CaptionEditContext.Provider value={inlineCaption && inlineCaption.id === selectedSequenceClip?.id && !playing ? {
      ...inlineCaption, range: activeWords, onText: editCaptionText, onRange: range => setWordSelection({ id: inlineCaption.id, ...range }), onExit: exitCaptionEdit,
    } : null}>
      <div
        ref={stageRef}
        className={`relative h-full max-h-full max-w-full overflow-hidden ${nativeShell ? '' : 'bg-black'}`}
        style={{ aspectRatio: previewAspect }}
        onDoubleClickCapture={event => {
          if (playing || tool !== 'select' || (event.target as HTMLElement).closest('[contenteditable]')) return;
          const caption = Array.from(event.currentTarget.querySelectorAll<HTMLElement>('[data-caption-id]')).reverse().find(el => {
            const r = el.getBoundingClientRect();
            return event.clientX >= r.left && event.clientX < r.right && event.clientY >= r.top && event.clientY < r.bottom;
          });
          const id = caption?.dataset.captionId;
          if (!id || !caption) return;
          event.stopPropagation();
          selectSequenceClip(id);
          setWordSelection(null);
          setInlineCaption({id, point: { x: event.clientX, y: event.clientY }});
        }}
        onContextMenu={(event) => event.preventDefault()}
      >
        {nativeShell ? (
          // native engine composites the real video BELOW this transparent stage (the page
          // is transparent here so it shows through); the web CaptionLayer renders on top,
          // synced to the playhead. Anything opaque here would hide the video, so only the
          // (transparent) caption overlay is drawn.
          renderCaptions.length && stageCssW > 0 ? (
            <div className="pointer-events-none absolute inset-0 overflow-hidden">
              <div style={{ transformOrigin: 'top left', transform: `scale(${stageCssW / captionDims.w})` }}>
                <CaptionLayer outW={captionDims.w} outH={captionDims.h} captions={renderCaptions} time={currentTime} />
              </div>
            </div>
          ) : null
        ) : (
          <TimelinePreview
            sequence={previewSequence}
            assets={stableSequenceAssets || EMPTY_ASSETS}
            blurRegionsAt={blurRegionsAt}
            currentTime={currentTime}
            seekRev={seekRev}
            playing={playing}
            format={editSequence?.format || initialSequence?.format || '9:16'}
            onTimeChange={handlePreviewTime}
            onEnded={handlePreviewEnded}
            className="h-full w-full"
            selectedClipId={selectedSequenceClipId}
            selectedClipIds={selectedSequenceClipIds}
            onPlacementChange={patches => updateSequenceClips(new Set([...patches.keys()].filter(id => !isLockedClip(id))),
              clip => patches.get(String(clip.id)) || {})}
            onPick={(clipId) => { if (clipId) selectSequenceClip(clipId); else clearSelection(); }}
            onPoint={handlePreviewPoint}
            onCaptionMove={(clipId, nudge) => {
              const c = allSequenceClips.find((x) => x.id === clipId);
              updateSequenceClip(clipId, { style: { ...((c?.style || {}) as Record<string, unknown>), x: nudge.x, y: nudge.y } } as Partial<SequenceClip>);
            }}
            rate={playRate}
            skimFrom={compact ? 4 : 5}
          />
        )}
        {playing && playRate !== 1 && !(compact && phoneControls) ? (
          <div className="pointer-events-none absolute right-2 top-2 z-30 rounded bg-black/70 px-2 py-0.5 text-sm font-semibold text-white" data-testid="play-rate">
            {rateText(playRate)}
          </div>
        ) : null}
        {/* Browser only: in the desktop app the NATIVE engine composites the pop-out
            (same clock = no drift, replaces the wipe). See project_production_native_rewrite_intent.
            Two hidden videos (color + matte-as-luma, both HW-decoded H.264) are merged on
            the canvas — see the draw effect above. */}
        {!nativeShell && activePopout ? (
          <>
            <svg width="0" height="0" className="absolute" aria-hidden>
              <filter id="dan-popout-luma-alpha"><feColorMatrix type="luminanceToAlpha" /></filter>
            </svg>
            <video
              key={activePopout.url}
              ref={popoutVideoRef}
              src={activePopout.url}
              muted
              playsInline
              preload="auto"
              onCanPlay={() => {
                // prime a decoded frame (a never-played <video> has none for the canvas to
                // draw), then honor the current play state so it still stops with the main.
                const v = popoutVideoRef.current;
                if (v) v.play().then(() => { if (!playingRef.current) v.pause(); }).catch(() => {});
              }}
              className="pointer-events-none absolute h-px w-px opacity-0"
            />
            <video
              key={activePopout.alphaUrl}
              ref={popoutAlphaRef}
              src={activePopout.alphaUrl}
              muted
              playsInline
              preload="auto"
              onCanPlay={() => {
                const v = popoutAlphaRef.current;
                if (v) v.play().then(() => { if (!playingRef.current) v.pause(); }).catch(() => {});
              }}
              className="pointer-events-none absolute h-px w-px opacity-0"
            />
            <canvas
              ref={popoutCanvasRef}
              className="pointer-events-none absolute z-10"
              style={{
                left: `${activePopout.pos.x * 100}%`,
                top: `${activePopout.pos.y * 100}%`,
                width: `${activePopout.pos.width * 100}%`,
                height: `${activePopout.pos.height * 100}%`,
              }}
            />
          </>
        ) : null}
        {/* pop-out bake progress: 0→100% HUD over the card position while the person is
            being matted. This DOM layer sits above the native video in the app too, so
            the bar is visible in both. */}
        {(() => {
          const entry = allSequenceClips
            .map((c) => ({ c, st: popoutPreviews[String(c.id)] }))
            .find(({ st }) => st?.preparing);
          if (!entry) return null;
          const box = popoutBox(entry.c);
          const pct = Math.max(0, Math.min(100, entry.st?.progress ?? 0));
          return (
            <div
              className="pointer-events-none absolute z-20 flex items-center justify-center"
              style={{ left: `${box.x * 100}%`, top: `${box.y * 100}%`, width: `${box.width * 100}%`, height: `${box.height * 100}%` }}
            >
              <div className="w-3/4 max-w-[260px] rounded-md bg-black/70 px-3 py-2 text-center">
                <div className="mb-1 text-[10px] text-white">飛び出しを生成中… {pct}%</div>
                <div className="h-1.5 w-full overflow-hidden rounded bg-white/20">
                  <div className="h-full rounded bg-sky-400 transition-[width] duration-500" style={{ width: `${pct}%` }} />
                </div>
              </div>
            </div>
          );
        })()}

        <div
          className={`absolute ${tool === 'select' ? 'pointer-events-none' : 'pointer-events-auto'}`}
          style={videoContentStyle}
          onPointerDown={handlePointerDown}
          onPointerMove={handlePointerMove}
          onPointerUp={handlePointerUp}
          onPointerLeave={handlePointerUp}
        />
        <div className="pointer-events-none absolute" style={videoContentStyle}>
          {annotations.filter(isActiveAnnotation).map((a) => {
            if (a.kind === 'rect') {
              const bd = (a.data || {}) as { track?: boolean; track_boxes?: Record<string, number[]>; keyframes?: Keyframe[]; kfMode?: boolean };
              // box position priority: manual keyframes > OCR track path > static box.
              const kf = a.intent === 'blur' && bd.keyframes && bd.keyframes.length ? keyframeBoxAt(bd.keyframes, currentTime) : null;
              const tracked = !kf && a.intent === 'blur' && bd.track ? trackedBoxAt(bd.track_boxes, currentTime) : null;
              const isKf = a.intent === 'blur' && !!bd.kfMode;
              const selectedThis = selectedIds.includes(a.id);
              const editable = isKf && selectedThis;
              return (
                <button
                  key={a.id}
                  type="button"
                  onClick={(e) => {
                    e.stopPropagation();
                    selectAnnotation(a.id, e.shiftKey || e.ctrlKey || e.metaKey);
                  }}
                  onPointerDown={editable ? (e) => startBlurBoxDrag(e, a, 'move') : undefined}
                  className={`pointer-events-auto absolute ${
                    // Only show the outline when SELECTED — an unselected region needs no
                    // chrome (the blur itself is already painted on the canvas). Still
                    // clickable (transparent) so it can be picked.
                    selectedThis
                      ? `border-2 border-yellow-300 ${a.intent === 'blur' ? '' : 'bg-red-500/15'}`
                      : 'border-0 bg-transparent'
                  } ${editable ? 'cursor-move' : ''}`}
                  style={{
                    // The blur itself is painted on the canvas (TimelinePreview blurRegions),
                    // so this is just a thin selectable outline — NO backdrop-filter (which
                    // flickered when the canvas repainted).
                    ...rectStyle(kf || tracked || a.data),
                  }}
                  title={a.note || a.intent}
                >
                  {editable ? (
                    <span
                      onPointerDown={(e) => startBlurBoxDrag(e, a, 'resize')}
                      className="absolute -bottom-1 -right-1 h-3 w-3 cursor-nwse-resize rounded-sm border border-yellow-300 bg-yellow-300/80"
                    />
                  ) : null}
                </button>
              );
            }
            if (a.kind === 'marker') {
              const p = a.data.point as Point | undefined;
              if (!p) return null;
              return (
                <button
                  key={a.id}
                  type="button"
                  onClick={(e) => {
                    e.stopPropagation();
                    selectAnnotation(a.id, e.shiftKey || e.ctrlKey || e.metaKey);
                  }}
                  className={`pointer-events-auto absolute h-4 w-4 -translate-x-1/2 -translate-y-1/2 rounded-full border-2 ${
                    selectedIds.includes(a.id) ? 'border-yellow-300 bg-yellow-300'
                      : (() => { const j = instrJobOf(a, instrJobs); return !j ? 'border-orange-300 bg-orange-400' : j.active ? 'animate-pulse border-amber-200 bg-amber-400' : j.state === 'completed' ? 'border-emerald-300 bg-emerald-400' : 'border-red-300 bg-red-500'; })()
                  }`}
                  style={{ left: `${p.x * 100}%`, top: `${p.y * 100}%` }}
                  title={a.note || a.intent}
                />
              );
            }
            return null;
          })}
          {pendingAnnotation?.kind === 'rect' && isActiveAnnotation(pendingAnnotation) ? (
            <div className="absolute border-2 border-orange-300 bg-orange-500/20" style={rectStyle(pendingAnnotation.data)} />
          ) : null}
          {pendingAnnotation?.kind === 'marker' && isActiveAnnotation(pendingAnnotation) && (pendingAnnotation.data.point as Point | undefined) ? (
            <div
              className="absolute h-4 w-4 -translate-x-1/2 -translate-y-1/2 rounded-full border-2 border-orange-300 bg-orange-400"
              style={{
                left: `${((pendingAnnotation.data.point as Point).x || 0) * 100}%`,
                top: `${((pendingAnnotation.data.point as Point).y || 0) * 100}%`,
              }}
            />
          ) : null}
          <svg className="absolute inset-0 h-full w-full" viewBox="0 0 100 100" preserveAspectRatio="none">
            {annotations
              .filter((a) => a.kind === 'freehand')
              .filter(isActiveAnnotation)
              .map((a) => {
                const points = (a.data.points as Point[] | undefined) || [];
                const d = points.map((p, i) => `${i === 0 ? 'M' : 'L'} ${p.x * 100} ${p.y * 100}`).join(' ');
                return (
                  <path
                    key={a.id}
                    d={d}
                    fill="none"
                    stroke={selectedIds.includes(a.id) ? '#fde047' : '#38bdf8'}
                    strokeWidth="0.7"
                    vectorEffect="non-scaling-stroke"
                  />
                );
              })}
            {draftPath && (
              <path
                d={draftPath.map((p, i) => `${i === 0 ? 'M' : 'L'} ${p.x * 100} ${p.y * 100}`).join(' ')}
                fill="none"
                stroke="#f97316"
                strokeWidth="0.7"
                vectorEffect="non-scaling-stroke"
              />
            )}
            {pendingAnnotation?.kind === 'freehand' && isActiveAnnotation(pendingAnnotation) && (
              <path
                d={((pendingAnnotation.data.points as Point[] | undefined) || []).map((p, i) => `${i === 0 ? 'M' : 'L'} ${p.x * 100} ${p.y * 100}`).join(' ')}
                fill="none"
                stroke="#fb923c"
                strokeWidth="0.9"
                vectorEffect="non-scaling-stroke"
              />
            )}
            {typePicker?.kind === 'freehand' && (
              <path
                d={((typePicker.data.points as Point[] | undefined) || []).map((p, i) => `${i === 0 ? 'M' : 'L'} ${p.x * 100} ${p.y * 100}`).join(' ')}
                fill="none"
                stroke="#fb923c"
                strokeWidth="0.9"
                strokeDasharray="2 1.5"
                vectorEffect="non-scaling-stroke"
              />
            )}
          </svg>
          {draftRectStyle && (
            <div className="absolute border-2 border-orange-400 bg-orange-500/15" style={draftRectStyle} />
          )}
          {typePicker ? (
            <>
              {typePicker.kind === 'rect' ? (
                <div className="absolute border-2 border-dashed border-orange-300 bg-orange-500/15" style={rectStyle(typePicker.data)} />
              ) : null}
              <div
                className="pointer-events-auto absolute z-30 flex -translate-x-1/2 items-center gap-0.5 rounded-md border border-white/15 bg-neutral-900/95 p-1 shadow-xl"
                style={{ left: `${clamp(typePicker.cx, 0.08, 0.92) * 100}%`, top: `${clamp(typePicker.cy, 0.04, 0.96) * 100}%` }}
                onPointerDown={(e) => e.stopPropagation()}
              >
                {RECT_INTENTS.map((it) => (
                  <button
                    key={it.value}
                    type="button"
                    className="rounded px-2 py-1 text-xs font-medium text-white hover:bg-white/20"
                    onClick={() => {
                      commitAnnotation({ kind: typePicker.kind, label: it.value, data: typePicker.data }, it.value);
                      setTypePicker(null);
                    }}
                  >
                    {it.label}
                  </button>
                ))}
                <button type="button" className="px-1 text-white/50 hover:text-white" title="取消" onClick={() => setTypePicker(null)}>
                  ✕
                </button>
              </div>
            </>
          ) : null}
          {/* Captions are composited by TimelinePreview onto the canvas (matches the
              final render); no separate HTML overlay needed here. */}
        </div>
      </div>
    </CaptionEditContext.Provider>
  );

  const phoneView = () => {
    const [fa, fb] = (editSequence?.format || initialSequence?.format || '9:16').split(':').map(Number);
    const ratio = fa && fb ? fa / fb : 9 / 16;
    // 縦持ち: 映像の上にも下にも帯を置かない（戻る・題・メニュー・再生・時刻は映像の中。2026-11-17 本人
    // 「プレビューとチャットの間の物を減らす。再生ボタンと時刻は YouTube みたいにプレビューの中に」）。
    // 下はタイムラインかチャットで、チャットは画面の半分以上を使う。
    const below = phoneChatOpen ? Math.max(320, Math.round(phoneVp.h * 0.55)) : 170;
    const videoH = Math.max(160, Math.round(Math.min(phoneVp.w / ratio, phoneVp.h - below)));
    const stripH = Math.max(110, phoneVp.h - videoH - 8);
    const playIcon = (big: boolean) => (playing ? (
      <svg viewBox="0 0 24 24" className={`${big ? 'h-9 w-9' : 'h-6 w-6'} fill-current`}><rect x="6" y="5" width="4" height="14" rx="1" /><rect x="14" y="5" width="4" height="14" rx="1" /></svg>
    ) : (
      <svg viewBox="0 0 24 24" className={`${big ? 'h-9 w-9' : 'h-6 w-6'} fill-current`}><path d="M8 5.5v13a1 1 0 0 0 1.5.86l10.4-6.5a1 1 0 0 0 0-1.72L9.5 4.64A1 1 0 0 0 8 5.5z" /></svg>
    ));
    const togglePlay = () => { phoneSetPlaying(!playingRef.current); setPhoneControls(true); };
    const openChat = () => { setPhoneChatOpen(true); setPhoneControls(true); };
    const closeChat = () => { setPhoneChatOpen(false); setPhoneControls(true); };
    const menuButton = (
      <button type="button" data-phone-menu onClick={() => setPhoneMenuOpen(true)} className="flex h-9 w-9 shrink-0 items-center justify-center rounded-full" aria-label="メニュー">
        <MoreVertical className="h-5 w-5" />
      </button>
    );
    const backButton = onBack ? (
      <button type="button" onClick={onBack} className="flex h-9 w-9 shrink-0 items-center justify-center rounded-full" aria-label="作品の一覧へ戻る">
        <ArrowLeft className="h-5 w-5" />
      </button>
    ) : null;
    // 速さ（声の高さはそのまま）。押すとボタンの上に、よく使う速さの札と ×1〜×5 のつまみ（0.1刻み）が開く。
    // つまみを動かしている間は数字だけ変え、指を止めて0.2秒か離した時に速さを替える（替えるたびに再生の輪を作り直すため）。
    const rateShown = phoneRateDraft ?? playRate;
    const rateButton = (
      <div className="relative shrink-0">
        <button
          type="button"
          data-phone-rate
          data-phone-rate-sliding={phoneRateSliding ? '1' : undefined}
          onClick={() => { if (rateSuppressClickRef.current) { rateSuppressClickRef.current = false; return; } setPhoneRateOpen((v) => !v); }}
          onPointerDown={onRatePointerDown}
          onPointerMove={onRatePointerMove}
          onPointerUp={endRateHold}
          onPointerCancel={endRateHold}
          onContextMenu={(e) => e.preventDefault()}
          style={{ touchAction: 'none', WebkitUserSelect: 'none', userSelect: 'none', WebkitTouchCallout: 'none' }}
          className={`flex h-9 min-w-[3.25rem] items-center justify-center rounded-full px-2 text-sm font-semibold tabular-nums ${playRate !== 1 || phoneRateOpen || phoneRateSliding ? 'bg-white text-black' : ''}`}
          aria-label={`再生の速さ ${rateText(playRate)}`}
        >
          {rateText(rateShown)}
        </button>
        {phoneRateSliding ? (
          <div data-phone-rate-slide className="pointer-events-none absolute bottom-11 right-0 z-40 w-[15rem] rounded-2xl bg-black/85 px-3 pb-3 pt-2 shadow-lg">
            <div className="text-center text-2xl font-bold tabular-nums text-sky-300" data-phone-rate-value>{rateText(rateShown)}</div>
            <div className="relative mt-1 h-1.5 rounded-full bg-white/25">
              <div className="absolute inset-y-0 left-0 rounded-full bg-sky-400" style={{ width: `${((rateShown - PHONE_RATE_MIN) / (PHONE_RATE_MAX - PHONE_RATE_MIN)) * 100}%` }} />
            </div>
            <div className="mt-1 flex justify-between text-[11px] tabular-nums text-white/60"><span>×1</span><span>← 遅く・速く →</span><span>×5</span></div>
          </div>
        ) : null}
        {phoneRateOpen ? (
          <div data-phone-rate-list className="absolute bottom-11 right-0 z-40 w-[17.5rem] rounded-2xl bg-black/85 px-3 pb-3 pt-2 shadow-lg">
            <div className="flex flex-row justify-between">
              {PHONE_RATES.map((r) => (
                <button
                  key={r}
                  type="button"
                  data-phone-rate-choice={r}
                  onClick={() => { phoneCommitRate(r); setPhoneRateOpen(false); setPhoneControls(true); }}
                  className={`h-9 shrink-0 whitespace-nowrap px-1.5 text-sm font-semibold tabular-nums ${r === rateShown ? 'text-sky-300' : 'text-white'}`}
                >
                  {rateText(r)}
                </button>
              ))}
            </div>
            <div className="pt-1 text-center text-[11px] text-white/60">長押しして左右に動かすと0.1ずつ変わります</div>
          </div>
        ) : null}
      </div>
    );
    const fullButton = phoneCanFull ? (
      <button type="button" data-phone-full onClick={phoneToggleFull} className="flex h-9 w-9 shrink-0 items-center justify-center rounded-full" aria-label={phoneFull ? '全画面をやめる' : '全画面'}>
        {phoneFull ? <Minimize className="h-5 w-5" /> : <Maximize className="h-5 w-5" />}
      </button>
    ) : null;
    // 横持ちの右上のチャットのボタン（縦持ちはタイムラインの右下の丸いボタンとチャットの帯の左の ⌄）
    const landChatButton = phoneChat ? (
      <button
        type="button"
        data-phone-chat-toggle
        onClick={() => (phoneChatOpen ? closeChat() : openChat())}
        className={`flex h-9 w-9 shrink-0 items-center justify-center rounded-full ${phoneChatOpen ? 'bg-white text-black' : ''}`}
        aria-label={phoneChatOpen ? 'チャットを閉じる' : 'チャット'}
      >
        <MessageSquare className="h-5 w-5" />
      </button>
    ) : null;
    const chatLead = !phoneLandscape ? (
      <button type="button" data-phone-chat-close onClick={closeChat} className="flex h-9 w-9 shrink-0 items-center justify-center rounded-full text-foreground hover:bg-muted" aria-label="タイムラインに戻る">
        <ChevronDown className="h-5 w-5" />
      </button>
    ) : (
      <button type="button" data-phone-chat-close onClick={closeChat} className="flex h-9 w-9 shrink-0 items-center justify-center rounded-full text-foreground hover:bg-muted" aria-label="チャットを閉じる">
        <ChevronRight className="h-5 w-5" />
      </button>
    );
    return (
      <div
        ref={editorRootRef}
        tabIndex={-1}
        data-phone-editor={phoneLandscape ? 'landscape' : 'portrait'}
        className="relative flex h-full min-h-0 w-full flex-col overflow-hidden bg-black text-foreground outline-none"
      >
        <style>{DAN_HANDS_CSS}</style>
        <div
          ref={previewAreaRef}
          data-phone-preview
          className={`flex items-center justify-center overflow-hidden bg-black ${phoneLandscape ? 'absolute inset-y-0 left-0' : 'relative w-full shrink-0'}`}
          style={phoneLandscape ? { right: phoneChatOpen && phoneChat ? 'min(420px, 50vw)' : 0 } : { height: videoH }}
        >
          {stageNode}
          <PhoneSwipeSurface
            ctl={phoneScrub}
            liveTimeRef={liveTimeRef}
            duration={contentDuration || 0}
            onSeek={seekTimeline}
            playing={playing}
            setPlaying={phoneSetPlaying}
            onTap={() => setPhoneControls((v) => !v)}
          />
          {phoneControls ? (
            <div className="pointer-events-none absolute inset-0 z-30 text-white" data-phone-overlay>
              <div className={`pointer-events-auto absolute inset-x-0 top-0 flex items-center gap-1 bg-gradient-to-b from-black/70 to-transparent pl-1 pb-5 pt-1 ${inCall ? 'pr-24' : 'pr-1'}`}>
                {backButton}
                <div className="min-w-0 flex-1 truncate px-1 text-sm font-semibold drop-shadow">{title || '作品'}</div>
                {phoneLandscape ? landChatButton : null}
                {menuButton}
              </div>
              <button
                type="button"
                data-phone-play
                onClick={togglePlay}
                className="pointer-events-auto absolute left-1/2 top-1/2 flex h-14 w-14 -translate-x-1/2 -translate-y-1/2 items-center justify-center rounded-full bg-black/45"
                aria-label={playing ? '一時停止' : '再生'}
              >
                {playIcon(true)}
              </button>
              <div className="pointer-events-auto absolute inset-x-0 bottom-0 bg-gradient-to-t from-black/75 to-transparent px-2 pb-1 pt-5">
                {phoneLandscape ? (
                  <PhoneTimeline lanes={phoneLanes} ctl={phoneScrub} liveTimeRef={liveTimeRef} duration={contentDuration || 0} onSeek={seekTimeline} playing={playing} setPlaying={phoneSetPlaying} height={56} dark />
                ) : null}
                <div className="flex items-center">
                  <PhoneTime ctl={phoneScrub} liveTimeRef={liveTimeRef} duration={contentDuration || 0} className="min-w-0 flex-1 px-1 font-mono text-xs tabular-nums text-white/90 drop-shadow" />
                  {rateButton}
                  {fullButton}
                </div>
                <PhoneSeekBar ctl={phoneScrub} liveTimeRef={liveTimeRef} duration={contentDuration || 0} onSeek={seekTimeline} playing={playing} setPlaying={phoneSetPlaying} />
              </div>
            </div>
          ) : (
            <PhoneSeekBar thin ctl={phoneScrub} liveTimeRef={liveTimeRef} duration={contentDuration || 0} onSeek={seekTimeline} playing={playing} setPlaying={phoneSetPlaying} />
          )}
        </div>
        {!phoneLandscape && !phoneChatOpen ? (
          <div className="relative min-h-0 flex-1 bg-background pt-2">
            <PhoneTimeline lanes={phoneLanes} ctl={phoneScrub} liveTimeRef={liveTimeRef} duration={contentDuration || 0} onSeek={seekTimeline} playing={playing} setPlaying={phoneSetPlaying} height={stripH} maxLane={40} />
            {phoneChat ? (
              <button
                type="button"
                data-phone-chat-toggle
                onClick={openChat}
                className="absolute bottom-4 right-4 z-10 flex h-14 w-14 items-center justify-center rounded-full bg-primary text-primary-foreground shadow-lg"
                aria-label="チャット"
              >
                <MessageSquare className="h-6 w-6" />
              </button>
            ) : null}
          </div>
        ) : null}
        {phoneChat ? (
          <div
            data-phone-chat
            className={`${phoneChatOpen ? 'flex' : 'hidden'} min-h-0 min-w-0 flex-col overflow-hidden bg-background ${phoneLandscape ? 'absolute bottom-0 right-0 top-0 z-40 border-l border-border' : 'flex-1'}`}
            style={phoneLandscape ? { width: 'min(420px, 50vw)' } : undefined}
          >
            <div className="min-h-0 min-w-0 flex-1">{phoneChat(chatLead)}</div>
          </div>
        ) : null}
        {phoneMenuOpen ? (
          <div className="fixed inset-0 z-[70] flex items-end bg-black/50" onClick={() => setPhoneMenuOpen(false)} data-phone-menu-sheet>
            <div className="max-h-[80%] w-full overflow-y-auto rounded-t-2xl bg-background p-3 text-foreground" onClick={(e) => e.stopPropagation()}>
              <div className="mb-2 flex gap-2">
                <Button variant="outline" className="flex-1" onClick={() => { undo(); }}>
                  <Undo2 className="mr-1 h-4 w-4" />元に戻す
                </Button>
                <Button variant="outline" className="flex-1" onClick={() => { redo(); }}>
                  <Redo2 className="mr-1 h-4 w-4" />やり直す
                </Button>
              </div>
              {headerTools ? <div className="mb-2">{headerTools}</div> : null}
              {xmlDownload}
              <Button variant="ghost" className="w-full" onClick={() => setPhoneMenuOpen(false)}>閉じる</Button>
            </div>
          </div>
        ) : null}
      </div>
    );
  };
  if (compact) return phoneView();

  return (
    <div
      ref={editorRootRef}
      tabIndex={-1}
      className={`flex h-full text-foreground outline-none ${nativeShell ? '' : 'bg-background'} ${embedded ? 'min-h-0' : 'min-h-screen'}`}
    >
      <style>{DAN_HANDS_CSS}</style>
      {danCursor?.edge ? (
        <div
          aria-hidden
          className="dan-glow pointer-events-none fixed z-[60] rounded-full"
          style={{
            ...(danCursor.edge === 'left' || danCursor.edge === 'right'
              ? { left: danCursor.x - 28, top: danCursor.y - 70, width: 56, height: 140 }
              : { left: danCursor.x - 70, top: danCursor.y - 28, width: 140, height: 56 }),
            background: 'radial-gradient(closest-side, rgba(56,189,248,.9), rgba(56,189,248,.35) 55%, rgba(56,189,248,0))',
            filter: 'blur(6px)',
            opacity: danReplay ? undefined : 0,
          }}
        />
      ) : null}
      {danCursor && !danCursor.edge ? (
        <div
          aria-hidden
          className="dan-hand pointer-events-none fixed z-[60]"
          style={{ left: danCursor.x, top: danCursor.y, opacity: danReplay ? 1 : 0 }}
        >
          <MousePointer2 className="h-5 w-5 fill-sky-400 text-white drop-shadow-[0_1px_2px_rgba(0,0,0,0.7)]" />
          <span className="ml-3 mt-[-2px] block w-fit rounded-full bg-sky-500 px-1.5 py-[1px] text-[10px] font-semibold leading-tight text-white shadow">ダン</span>
        </div>
      ) : null}
      {marquee ? (
        <div
          className="pointer-events-none fixed z-50 border border-sky-400 bg-sky-400/15"
          style={{
            left: Math.min(marquee.x0, marquee.x1),
            top: Math.min(marquee.y0, marquee.y1),
            width: Math.abs(marquee.x1 - marquee.x0),
            height: Math.abs(marquee.y1 - marquee.y0),
          }}
        />
      ) : null}
      {clipMenu ? (
        <>
          <div className="fixed inset-0 z-50" onClick={() => setClipMenu(null)} onContextMenu={(e) => { e.preventDefault(); setClipMenu(null); }} />
          <div className="fixed z-[51] min-w-[180px] rounded-md border border-border bg-popover py-1 text-sm shadow-lg"
            style={{ left: Math.min(clipMenu.x, window.innerWidth - 260), top: Math.max(8, Math.min(clipMenu.y, window.innerHeight - 400)) }}>
            {[
              { label: 'コピー', key: 'Ctrl+C', run: () => { copySelectedClips(); } },
              { label: '切り取り', key: 'Ctrl+X', run: () => { if (copySelectedClips()) deleteSelected(); } },
              { label: '複製（すぐ後ろに）', key: 'Ctrl+D', run: () => duplicateSelectedClips() },
              ...(hasClipClipboard ? [
                { label: '再生位置に貼り付け', key: 'Ctrl+V', run: () => pasteClips() },
                { label: '赤線に割り込んで貼り付け', key: 'Ctrl+Shift+V', run: () => pasteClips('insert') },
                { label: '上書きで貼り付け', key: 'Ctrl+Alt+V', run: () => pasteClips('overwrite') },
              ] : []),
              { label: 'つなぐ／つなぎを外す', key: 'Ctrl+L', run: () => toggleLinkSelected() },
              { label: '赤線から後ろを全部選ぶ', key: 'A', run: () => selectByPlayhead('after') },
              { label: '消して詰める', key: 'Shift+Delete', run: () => rippleDelete() },
              { label: '消す（隙間を残す）', key: rippleOn && clipLanes.get(String(clipMenu.clip.id))?.layer === mainLayer && clipLanes.get(String(clipMenu.clip.id))?.zone === 'visual' ? '' : 'Delete', run: () => deleteSelected() },
            ].map((item) => (
              <button key={item.label} type="button" className="flex w-full items-center justify-between gap-4 px-3 py-1.5 text-left hover:bg-muted"
                onClick={() => { setClipMenu(null); item.run(); }}>
                <span>{item.label}</span><span className="text-[11px] text-muted-foreground">{item.key}</span>
              </button>
            ))}
            {clipMenu.clip.asset_id && laneClipLookup.get(clipMenu.clip.id)?.itemType === 'video' ? (
              <>
                <div className="my-1 border-t border-border" />
                <button type="button" className="flex w-full items-center gap-2 px-3 py-1.5 text-left hover:bg-muted"
                  onClick={() => { const c = clipMenu.clip; setClipMenu(null); insertFreezeRipple(c); }}>
                  ⏸ ここを静止画にする（5秒・以降をずらす）
                </button>
              </>
            ) : null}
          </div>
        </>
      ) : null}
      {gapMenu ? (
        <>
          <div className="fixed inset-0 z-50" onClick={() => setGapMenu(null)} onContextMenu={(e) => { e.preventDefault(); setGapMenu(null); }} />
          <div data-gap-menu className="fixed z-[51] min-w-[200px] rounded-md border border-border bg-popover py-1 text-sm shadow-lg"
            style={{ left: Math.min(gapMenu.x, window.innerWidth - 240), top: Math.min(gapMenu.y, window.innerHeight - 120) }}>
            {gapMenu.gap[0] >= 0 ? (
              <button type="button" className="flex w-full items-center justify-between gap-4 px-3 py-1.5 text-left hover:bg-muted"
                onClick={() => { const g = gapMenu.gap; setGapMenu(null); closeGaps(g); }}>
                <span>この隙間を詰める</span><span className="text-[11px] text-muted-foreground">{(gapMenu.gap[1] - gapMenu.gap[0]).toFixed(1)}秒</span>
              </button>
            ) : null}
            <button type="button" className="flex w-full items-center px-3 py-1.5 text-left hover:bg-muted"
              onClick={() => { setGapMenu(null); closeGaps(); }}>
              メインの隙間を全部詰める
            </button>
            {hasClipClipboard ? (
              <button type="button" className="flex w-full items-center justify-between gap-4 px-3 py-1.5 text-left hover:bg-muted"
                onClick={() => { setGapMenu(null); pasteClips('insert'); }}>
                <span>赤線に割り込んで貼り付け</span><span className="text-[11px] text-muted-foreground">Ctrl+Shift+V</span>
              </button>
            ) : null}
          </div>
        </>
      ) : null}
      <main className="flex min-w-0 flex-1 flex-col">
        <div className={`flex shrink-0 items-center gap-2 border-b border-border px-4 py-3 ${inCall ? 'pr-14' : ''}`}>
          {onBack ? (
            <Button variant="ghost" size="sm" onClick={onBack}>
              <ArrowLeft className="h-4 w-4" />
            </Button>
          ) : null}
          <div className="min-w-0 flex-1">
            <div className="truncate text-sm font-semibold">{title || 'Dan Review Editor'}</div>
            {title ? null : <div className="truncate text-xs text-muted-foreground">{videoPath || videoUrl || 'No video selected'}</div>}
          </div>
          {headerTools}
          <Button variant="ghost" size="sm" onClick={undo} title="元に戻す (Ctrl+Z)">
            <Undo2 className="h-4 w-4" />
          </Button>
          <Button variant="ghost" size="sm" onClick={redo} title="やり直す (Ctrl+Shift+Z)">
            <Redo2 className="h-4 w-4" />
          </Button>
          <Button variant="outline" size="sm" className={compact ? 'hidden' : ''} onClick={() => void saveSession()} disabled={isSaving}>
            <Save className="mr-1 h-4 w-4" />
            Save
          </Button>
          {xmlDownload}
          {onExecute && !compact ? (
            <Button
              size="sm"
              disabled={isSaving}
              title="今のタイムラインをMP4に書き出します（投稿・共有用）"
              onClick={async () => {
                await saveSession();
                await onExecute(payload);
              }}
            >
              MP4で書き出す
            </Button>
          ) : null}
        </div>

        <div className="flex flex-1 overflow-hidden">
          <div className={`flex min-w-0 flex-1 flex-col ${nativeShell ? '' : 'bg-neutral-950'}`}>
            {/* 上の段: プレビューと、選んだ物の調整欄。調整欄は選んだ時だけ出て、タイムラインの幅は変えない */}
            <div className="flex min-h-0 flex-1">
            <div
              ref={previewAreaRef}
              className={`relative flex min-h-0 min-w-0 flex-1 items-center justify-center ${previewFullscreen ? 'bg-black p-0' : 'p-4'}`}
              onDoubleClick={(event) => { if (event.target === event.currentTarget) togglePreviewFullscreen(); }}
            >
              {previewFullscreen ? (
                <FullscreenBar
                  hostRef={previewAreaRef}
                  playing={playing}
                  duration={contentDuration || 0}
                  liveTimeRef={liveTimeRef}
                  onTogglePlay={() => setPlaying((p) => !p)}
                  onSeek={(t) => seekTimeline(t)}
                  onSetPlaying={(p) => setPlaying(p)}
                />
              ) : null}
              {stageNode}
            </div>
            {showInspector && !compact ? (
            <aside data-clip-inspector className="flex w-[360px] shrink-0 flex-col overflow-y-auto border-l border-border bg-background" aria-label="選んだ物の調整">
              <div className={sidePanelTop || pendingAnnotation ? 'p-3' : 'hidden'}>
                {sidePanelTop}
                {pendingAnnotation ? (
                  <div className="mb-3 rounded-md border border-orange-300 bg-orange-50 p-3 text-sm text-orange-950">
                    <div className="mb-2 flex items-center justify-between">
                      <div className="font-medium">未確定指示</div>
                      <Button variant="ghost" size="sm" onClick={() => setPendingAnnotation(null)}>
                        取消
                      </Button>
                    </div>
                    <div className="grid grid-cols-2 gap-2">
                      <div>
                        <Label className="text-xs text-orange-950">Start</Label>
                        <Input
                          type="number"
                          step="0.1"
                          value={pendingAnnotation.start}
                          onChange={(e) => updatePending({ start: Number(e.target.value) })}
                        />
                      </div>
                      <div>
                        <Label className="text-xs text-orange-950">End</Label>
                        <Input
                          type="number"
                          step="0.1"
                          value={pendingAnnotation.end ?? pendingAnnotation.start}
                          onChange={(e) => updatePending({ end: Number(e.target.value) })}
                        />
                      </div>
                    </div>
                    <select
                      value={pendingAnnotation.intent}
                      onChange={(e) => updatePending({ intent: e.target.value })}
                      className="mt-2 h-9 w-full rounded-md border border-orange-200 bg-white px-2 text-sm"
                    >
                      {INTENTS.map((it) => (
                        <option key={it.value} value={it.value}>{it.label}</option>
                      ))}
                    </select>
                    {pendingAnnotation.intent === 'blur' && pendingAnnotation.kind === 'rect' ? (
                      <label className="mt-2 flex items-center gap-2 rounded-md border border-orange-200 bg-white p-2 text-xs text-orange-950">
                        <input
                          type="checkbox"
                          checked={!!(pendingAnnotation.data as { track?: boolean } | undefined)?.track}
                          onChange={(e) => updatePending({ data: { ...((pendingAnnotation.data as object) || {}), track: e.target.checked } })}
                        />
                        追従ぼかし（動く対象を追いかける／OFF＝静止のまま）
                      </label>
                    ) : null}
                    {pendingAnnotation.intent === 'blur' ? null : (
                      <Textarea
                        className="mt-2 bg-white"
                        value={pendingAnnotation.note || ''}
                        onChange={(e) => updatePending({ note: e.target.value })}
                        rows={3}
                        placeholder="この範囲でDanにやってほしいこと"
                      />
                    )}
                    <Button className="mt-2 w-full" size="sm" onClick={confirmPendingAnnotation}>
                      <Check className="mr-1 h-4 w-4" />
                      {pendingAnnotation.intent === 'blur' ? 'ぼかしを追加' : 'タイムラインに追加'}
                    </Button>
                  </div>
                ) : null}
              </div>

              {selected && (
                <div className="space-y-2 border-t border-border p-3">
                  <div className="flex items-center justify-between">
                    <div className="text-sm font-medium">選択中</div>
                    <Button variant="ghost" size="sm" onClick={deleteSelected}>
                      <Trash2 className="h-4 w-4" />
                    </Button>
                  </div>
                  <div className="grid grid-cols-2 gap-2">
                    <div className="space-y-1">
                      <div className="flex items-center justify-between text-[10px] text-muted-foreground">
                        <span>開始（秒）</span>
                        <button type="button" className="rounded bg-muted px-1.5 py-0.5 hover:bg-muted/70" title="開始を再生位置（赤線）に" onClick={() => updateSelected({ start: Number(currentTime.toFixed(2)) })}>
                          ＝再生位置
                        </button>
                      </div>
                      <Input
                        type="number"
                        step="0.1"
                        value={selected.start}
                        onChange={(e) => updateSelected({ start: Number(e.target.value) })}
                      />
                    </div>
                    <div className="space-y-1">
                      <div className="flex items-center justify-between text-[10px] text-muted-foreground">
                        <span>終了（秒）</span>
                        <button type="button" className="rounded bg-muted px-1.5 py-0.5 hover:bg-muted/70" title="終了を再生位置（赤線）に" onClick={() => updateSelected({ end: Number(currentTime.toFixed(2)) })}>
                          ＝再生位置
                        </button>
                      </div>
                      <Input
                        type="number"
                        step="0.1"
                        value={selected.end ?? selected.start}
                        onChange={(e) => updateSelected({ end: Number(e.target.value) })}
                      />
                    </div>
                  </div>
                  <select
                    value={selected.intent}
                    onChange={(e) => updateSelected({ intent: e.target.value })}
                    className="h-9 w-full rounded-md border border-input bg-background px-2 text-sm"
                  >
                    {INTENTS.map((it) => (
                      <option key={it.value} value={it.value}>{it.label}</option>
                    ))}
                  </select>
                  {selected.intent === 'blur' && selected.kind === 'rect' ? (() => {
                    const sd = (selected.data || {}) as { track?: boolean; track_text?: string; kfMode?: boolean; keyframes?: Keyframe[]; x?: number; y?: number; width?: number; height?: number };
                    const analyzed = typeof sd.track_text === 'string';
                    const tracked = !!sd.track_text;
                    const isTracking = trackingId === selected.id;
                    const kfs = Array.isArray(sd.keyframes) ? sd.keyframes : [];
                    const mode = sd.kfMode ? 'kf' : sd.track ? 'track' : 'static';
                    const curBox = () => (kfs.length ? (keyframeBoxAt(kfs, currentTime) || { x: Number(sd.x || 0), y: Number(sd.y || 0), width: Number(sd.width || 0.1), height: Number(sd.height || 0.1) }) : { x: Number(sd.x || 0), y: Number(sd.y || 0), width: Number(sd.width || 0.1), height: Number(sd.height || 0.1) });
                    const tab = (active: boolean) => `flex-1 rounded px-2 py-1 text-xs ${active ? 'bg-sky-500 text-white' : 'bg-background text-muted-foreground'}`;
                    return (
                      <div className="space-y-2 rounded-md border border-sky-500/40 bg-sky-500/10 p-2">
                        <div className="flex gap-1">
                          <button type="button" className={tab(mode === 'static')} onClick={() => updateSelected({ data: { ...sd, track: false, kfMode: false } })}>静止</button>
                          <button type="button" className={tab(mode === 'track')} onClick={() => updateSelected({ data: { ...sd, track: true, kfMode: false } })}>追従</button>
                          <button type="button" className={tab(mode === 'kf')} onClick={() => updateSelected({ data: kfs.length ? { ...sd, kfMode: true, track: false } : { ...sd, kfMode: true, track: false, keyframes: [{ t: Number(currentTime.toFixed(2)), ...curBox() }] } })}>キーフレーム</button>
                        </div>
                        {mode === 'kf' ? (
                          <div className="space-y-1">
                            <Button size="sm" className="w-full" onClick={() => upsertKeyframe(selected.id, curBox())}>◆ 赤線にキーフレームを打つ</Button>
                            <p className="text-[10px] text-muted-foreground">プレビューの枠をドラッグ（右下角でサイズ変更）すると、赤線の位置にキーフレームが打たれます。2点以上で間は自動補間。</p>
                            {kfs.length ? (
                              <div className="max-h-24 space-y-0.5 overflow-y-auto rounded border border-border bg-background/60 p-1">
                                {kfs.map((k) => (
                                  <div key={k.t} className="flex items-center justify-between px-1 text-[10px]">
                                    <button type="button" className="tabular-nums hover:underline" onClick={() => seekTimeline(k.t)}>◆ {fmtTime(k.t)}</button>
                                    <button type="button" className="text-red-400 hover:text-red-300" onClick={() => removeKeyframe(selected.id, k.t)}>削除</button>
                                  </div>
                                ))}
                              </div>
                            ) : <p className="text-[10px] text-muted-foreground">まだキーフレームがありません。</p>}
                          </div>
                        ) : mode === 'track' ? (
                          <div className="space-y-1">
                            <Button size="sm" className="w-full" disabled={isTracking || !onTrackBlur} onClick={() => runTrackBlur(selected)}>
                              {isTracking ? '解析中…' : analyzed ? '再解析' : '▶ 解析（文字を追跡）'}
                            </Button>
                            <p className="text-[10px] text-muted-foreground">
                              {isTracking
                                ? '解析中…文字を探して追跡しています。'
                                : tracked
                                  ? `✓「${sd.track_text}」を追跡（${fmtTime(selected.start)}〜${fmtTime(selected.end)}）。クリップ尺はこの範囲に自動調整。`
                                  : analyzed
                                    ? '文字が見つかりませんでした。枠を文字に合わせて再解析（任意物体の追従は近日対応）。'
                                    : '隠したい文字を枠で囲んで「解析」を押すと、その文字を追ってぼかし、クリップ尺も自動で決まります。'}
                            </p>
                          </div>
                        ) : (
                          <p className="text-[10px] text-muted-foreground">この枠で静止ぼかし（機械処理・即時）。</p>
                        )}
                      </div>
                    );
                  })() : null}
                  {(() => {
                    const sd = (selected.data || {}) as InstrData;
                    const isGen = selected.intent === 'generate';
                    const genMode = isGen ? (sd.mode === 'ai' ? 'ai' : 'find') : null;
                    const toDan = selected.intent === 'comment' || genMode === 'find';
                    const job = instrJobOf(selected, instrJobs);
                    const tab = (active: boolean) => `flex-1 rounded px-2 py-1 text-xs ${active ? 'bg-amber-500 text-black' : 'bg-background text-muted-foreground'}`;
                    const send = () => { if (toDan) void sendInstruction(selected); else if (genMode === 'ai') void runExecuteClip(selected); };
                    return (
                      <>
                        {isGen ? (
                          <div className="flex gap-1 rounded-md border border-amber-500/40 bg-amber-500/10 p-1">
                            <button type="button" className={tab(genMode === 'find')} onClick={() => updateSelected({ data: { ...sd, mode: 'find' } })}>素材を探して入れる</button>
                            <button type="button" className={tab(genMode === 'ai')} onClick={() => updateSelected({ data: { ...sd, mode: 'ai' } })}>AIで作る</button>
                          </div>
                        ) : null}
                        <Textarea
                          key={selected.id}
                          autoFocus={focusNoteId === selected.id}
                          onFocus={() => { if (focusNoteId === selected.id) setFocusNoteId(null); }}
                          value={selected.note || ''}
                          onChange={(e) => updateSelected({ note: e.target.value })}
                          onKeyDown={(e) => {
                            // Ctrl(⌘)+Enter で送る。文字を打っている間はタイムラインのキー操作に渡さない
                            e.stopPropagation();
                            if (e.key === 'Enter' && (e.ctrlKey || e.metaKey) && (toDan || genMode === 'ai')) { e.preventDefault(); send(); }
                          }}
                          rows={3}
                          placeholder={selected.intent === 'blur'
                            ? 'メモ（任意）'
                            : genMode === 'ai'
                              ? 'このクリップに映したいもの（例: 朝の光の入るサロンで、スタイリストが笑顔で髪を整える。カメラはゆっくり寄る）'
                              : genMode === 'find'
                                ? 'この区間に入れたい映像（例: 札束を数える手元のアップ。実写で）'
                                : 'ここでダンにやってほしいこと（例: ここに和太鼓のドンを入れて）'}
                        />
                        {genMode === 'ai' ? (() => {
                          const span = Math.max(0.1, (selected.end ?? selected.start + 5) - selected.start);
                          const fit = aiModelsForLength(span);
                          const model = aiModelFor(span, sd.model);
                          const makes = aiDurationFor(model, span);
                          return (
                            <div className="space-y-1">
                              <select
                                value={model.id}
                                onChange={(e) => updateSelected({ data: { ...sd, model: e.target.value } })}
                                className="h-9 w-full rounded-md border border-input bg-background px-2 text-sm"
                                aria-label="AIのモデル"
                              >
                                {fit.map((m) => (
                                  <option key={m.id} value={m.id}>{m.label}（{m.note}・{m.durations[m.durations.length - 1]}秒まで）</option>
                                ))}
                              </select>
                              <p className="text-[10px] text-muted-foreground">
                                クリップの長さ {span.toFixed(1)}秒 → {model.label}で{makes}秒の映像を作り、このクリップの長さで置きます。
                              </p>
                            </div>
                          );
                        })() : null}
                        {job ? (
                          <div className={`rounded-md border p-2 text-xs ${job.active ? 'border-amber-400/60 bg-amber-500/10' : job.state === 'completed' ? 'border-emerald-400/60 bg-emerald-500/10' : 'border-red-400/60 bg-red-500/10'}`}>
                            <div className="flex items-center gap-1.5 font-medium">
                              {job.active ? <span className="inline-block h-2 w-2 animate-pulse rounded-full bg-amber-400" /> : null}
                              {job.active ? (job.state === 'running' ? 'ダンが作業中' : 'ダンに送りました（順番待ち）') : job.state === 'completed' ? '✓ ダンが直しました' : `止まりました（${job.label}）`}
                            </div>
                            {job.active && job.progress ? <div className="mt-1 text-muted-foreground">{job.progress}</div> : null}
                            {!job.active && job.result ? <div className="mt-1 line-clamp-4 whitespace-pre-wrap text-muted-foreground">{job.result}</div> : null}
                            {!job.active ? <div className="mt-1 text-[10px] text-muted-foreground">足りなければ言葉を書き足して、もう一度送れます（消さなくて大丈夫です）。不要になったら Delete で消せます。</div> : null}
                          </div>
                        ) : null}
                        {toDan ? (
                          <Button size="sm" className="w-full" disabled={sendingId === selected.id || !(selected.note || '').trim()} onClick={send}>
                            {sendingId === selected.id ? '送っています…' : job ? '書き直して、もう一度送る' : 'ダンに送る（Ctrl+Enter）'}
                          </Button>
                        ) : genMode === 'ai' && onGenerateClip ? (
                          <Button size="sm" className="w-full" disabled={executingId === selected.id} onClick={send}>
                            {executingId === selected.id ? '実行中…' : '▶ AIで映像を作る'}
                          </Button>
                        ) : null}
                        {toDan && !job ? (
                          <p className="text-[10px] text-muted-foreground">送るとすぐ、エディターのダンがこの指示だけを直し始めます。いくつ送っても、それぞれ並んで進みます。結果はこの欄に出ます（チャットには出しません）。</p>
                        ) : null}
                      </>
                    );
                  })()}
                </div>
              )}

              {selectedSequenceClip && (
                <div className="space-y-2 border-t border-border p-3">
                  <div className="flex items-center justify-between">
                    <div className="text-sm font-medium">選択中クリップ</div>
                    <div className="flex items-center gap-1">
                      <Button variant="ghost" size="sm" className="h-7 px-2 text-[11px]" title="すぐ後ろに複製（Ctrl+D）。コピーは Ctrl+C、再生位置に貼り付けは Ctrl+V、Alt を押しながら引きずっても複製できます" onClick={duplicateSelectedClips}>
                        複製
                      </Button>
                      <Button variant="ghost" size="sm" className="h-7 px-2 text-[11px]" title="詰めて削除（後続を前へ・Shift+Delete）" onClick={rippleDelete}>
                        詰めて削除
                      </Button>
                      <Button variant="ghost" size="sm" className="h-7 w-7 p-0" title="削除（穴あき・Delete）" onClick={deleteSelected}>
                        <Trash2 className="h-4 w-4" />
                      </Button>
                    </div>
                  </div>
                  {selectedSequenceClip.ae_text && roomId && contentId && selectedSequenceClip.asset_id && (
                    <TypographyPanel key={JSON.stringify([selectedSequenceClip.id, selectedSequenceClip.asset_id, selectedSequenceClip.ae_text])}
                      room={roomId} content={contentId} clip={String(selectedSequenceClip.id)} asset={selectedSequenceClip.asset_id}
                      spec={selectedSequenceClip.ae_text} locked={isLockedClip(selectedSequenceClip.id)}
                      sourceStart={Number(selectedSequenceClip.source_start ?? 0)}
                      sourceEnd={Number(selectedSequenceClip.source_end ?? ((selectedSequenceClip.source_start ?? 0)
                        + (selectedSequenceClip.timeline_end - selectedSequenceClip.timeline_start) * (selectedSequenceClip.speed ?? 1)))}
                      onSaved={() => onExternalEditRef.current?.()} />
                  )}
                  {clipAuthor && clipAuthor.id === selectedSequenceClip.id ? (
                    <div className="text-[11px] text-muted-foreground" data-testid="clip-last-changed">
                      {clipAuthor.label
                        ? <>最後に動かした人: <span className={clipAuthor.kind === 'owner' ? 'font-medium text-foreground' : 'font-medium text-violet-700'}>{clipAuthor.label}</span>
                            {' '}{new Date(clipAuthor.t * 1000).toLocaleString('ja-JP', { month: 'numeric', day: 'numeric', hour: '2-digit', minute: '2-digit' })}
                            {clipAuthor.what.length ? `（${clipAuthor.what.join('・')}）` : ''}</>
                        : '最後に動かした人: 記録なし（記録を始める前の変更）'}
                    </div>
                  ) : null}
                  {roomId && contentId ? (() => {
                    const ids = selectedSequenceClipIds.length > 1 ? selectedSequenceClipIds : [selectedSequenceClip.id];
                    const key = ids.join(',');
                    const text = clipCommentDraft.key === key ? clipCommentDraft.text : '';
                    const seen = new Set<string>();
                    const history = ids.flatMap((id) => clipCommentsByClip.get(id) || [])
                      .filter((a) => !(a.data as { resolved?: boolean } | undefined)?.resolved)
                      .filter((a) => (seen.has(a.id) ? false : (seen.add(a.id), true)))
                      .slice(-5);
                    const send = async () => {
                      if (clipCommentSending) return;
                      if (await sendClipComment(ids, text)) setClipCommentDraft({ key, text: '' });
                    };
                    return (
                      <div className="space-y-1.5 rounded-md border border-sky-400/50 bg-sky-500/5 p-2" data-testid="clip-comment">
                        <div className="text-xs font-medium">{ids.length > 1 ? `選んだ${ids.length}個のクリップにコメント` : 'このクリップにコメント'}</div>
                        {history.map((a) => {
                          const job = instrJobOf(a, instrJobs);
                          return (
                            <div key={a.id} data-clip-comment-row className={`rounded border p-1.5 text-[11px] ${!job ? 'border-border' : job.active ? 'border-amber-400/60 bg-amber-500/10' : job.state === 'completed' ? 'border-emerald-400/60 bg-emerald-500/10' : 'border-red-400/60 bg-red-500/10'}`}>
                              <div className="flex items-start justify-between gap-1">
                                <div className="min-w-0 flex-1 whitespace-pre-wrap text-foreground">{a.note}</div>
                                <button type="button" className="shrink-0 text-[10px] text-muted-foreground hover:text-red-400" title="このコメントを消す（直した結果は残ります）" onClick={() => removeClipComment(a.id)}>消す</button>
                              </div>
                              <div className="mt-0.5 flex items-center gap-1 font-medium">
                                {job?.active ? <span className="inline-block h-1.5 w-1.5 animate-pulse rounded-full bg-amber-400" /> : null}
                                {!job ? '送っています…' : job.active ? (job.state === 'running' ? 'ダンが作業中' : '順番待ち') : job.state === 'completed' ? '✓ ダンが直しました' : `止まりました（${job.label}）`}
                                {job && !job.active ? (
                                  <button type="button" data-clip-comment-resolve className="ml-auto rounded border border-emerald-400/60 px-1 text-[10px] text-emerald-300 hover:bg-emerald-500/20"
                                    title="解決済みにして、クリップの印とこの欄から外します"
                                    onClick={() => setAnnotations((prev) => prev.map((x) => (x.id === a.id ? { ...x, data: { ...(x.data || {}), resolved: true, resolved_at: new Date().toISOString() } } : x)))}>
                                    解決済みにする
                                  </button>
                                ) : null}
                              </div>
                              {job?.active && job.progress ? <div className="mt-0.5 text-muted-foreground">{job.progress}</div> : null}
                              {job && !job.active && job.result ? <div className="mt-0.5 line-clamp-4 whitespace-pre-wrap text-muted-foreground">{job.result}</div> : null}
                            </div>
                          );
                        })}
                        <Textarea
                          key={`cc-${key}`}
                          value={text}
                          onChange={(e) => setClipCommentDraft({ key, text: e.target.value })}
                          onKeyDown={(e) => {
                            // Ctrl(⌘)+Enter で送る。文字を打っている間はタイムラインのキー操作に渡さない
                            e.stopPropagation();
                            if (e.key === 'Enter' && (e.ctrlKey || e.metaKey)) { e.preventDefault(); void send(); }
                          }}
                          rows={3}
                          placeholder={history.length ? '足りない所を書き足して、もう一度送れます' : 'このクリップをどう直してほしいか（例: もっと大きく出して。文字は明朝体に）'}
                        />
                        <Button size="sm" className="w-full" disabled={clipCommentSending || !text.trim()} onClick={() => void send()}>
                          {clipCommentSending ? '送っています…' : 'ダンに送る（Ctrl+Enter）'}
                        </Button>
                      </div>
                    );
                  })() : null}
                  <Input
                    value={selectedSequenceClip.label || ''}
                    onChange={(e) => updateSelectedSequenceClip({ label: e.target.value })}
                    placeholder="クリップ名"
                  />
                  <div className="grid grid-cols-2 gap-2">
                    <Input
                      type="number"
                      step="0.1"
                      value={selectedSequenceClip.timeline_start}
                      onChange={(e) => updateSelectedSequenceClip({ timeline_start: Number(e.target.value) })}
                    />
                    <Input
                      type="number"
                      step="0.1"
                      value={selectedSequenceClip.timeline_end}
                      onChange={(e) => updateSelectedSequenceClip({ timeline_end: Number(e.target.value) })}
                    />
                  </div>
                  <SceneClipPanel key={selectedSequenceClip.id} clip={selectedSequenceClip} onChange={(scene) => updateSelectedSequenceClip({ scene } as Partial<SequenceClip>)} />
                  {clipLanes.get(String(selectedSequenceClip.id))?.zone !== 'audio' ? (
                    <BlendSelect clip={selectedSequenceClip} onChange={(blend) => updateSelectedSequenceClip({ blend } as Partial<SequenceClip>)} />
                  ) : null}
                  {(selectedSequenceClip.track === 'video' || selectedSequenceClip.asset_id) ? (
                    <div className="grid grid-cols-2 gap-2">
                      <Input
                        type="number"
                        step="0.1"
                        value={selectedSequenceClip.source_start || 0}
                        onChange={(e) => updateSelectedSequenceClip({ source_start: Number(e.target.value) })}
                      />
                      <Input
                        type="number"
                        step="0.1"
                        value={selectedSequenceClip.source_end || 0}
                        onChange={(e) => updateSelectedSequenceClip({ source_end: Number(e.target.value) })}
                      />
                    </div>
                  ) : null}
                  {selectedSequenceClip.asset_id && clipLanes.get(String(selectedSequenceClip.id))?.zone !== 'audio' && isOneForm(selectedSequenceClip)
                    && !(selectedSequenceClip.effects || []).some((e) => e.type === 'popout') ? (
                    <MotionPanel
                      clip={selectedSequenceClip}
                      time={currentTime}
                      fps={Number((editSequence as { frame_rate?: number } | null)?.frame_rate) || 30}
                      onChange={updateSelectedSequenceClip}
                      onSeek={(t) => seekTimeline(t)}
                    />
                  ) : selectedSequenceClip.asset_id && (selectedSequenceClip.track === 'video' || selectedSequenceClip.track === 'overlay') ? (
                    // (old form, until the server converts it) Unified サイズ/左右/上下 for EVERY video/overlay clip (no clip-specific
                    // panel). A PiP/wipe (position box) and a base clip (transform) both expose
                    // the same three controls; we map them to whichever field the clip uses.
                    (() => {
                      const pos = selectedSequenceClip.position;
                      // A pop-out is an alpha overlay positioned by its `position` box, so it's always a
                      // PiP even at full-frame — otherwise the size/move sliders would (wrongly) write
                      // `transform`, which the native overlay path ignores → edits do nothing. Treat any
                      // clip carrying the pop-out effect as PiP so the sliders drive `position` (which
                      // the engine applies instantly, no re-bake).
                      const isPopoutClip = (selectedSequenceClip.effects || []).some((e) => e.type === 'popout');
                      const isPip = !!pos && (isPopoutClip
                        || !(pos.x <= 0.001 && pos.y <= 0.001 && pos.width >= 0.999 && pos.height >= 0.999));
                      let size: number, lr: number, ud: number;
                      if (isPip && pos) {
                        size = (pos.width + pos.height) / 2;
                        lr = pos.x + pos.width / 2 - 0.5;
                        ud = pos.y + pos.height / 2 - 0.5;
                      } else {
                        const tf = selectedSequenceClip.transform || { scale: 1, x: 0, y: 0 };
                        size = tf.scale; lr = tf.x; ud = tf.y;
                      }
                      const apply = (nextSize: number, nextLr: number, nextUd: number) => {
                        if (isPip && pos) {
                          const aspect = pos.height > 0 ? pos.width / pos.height : 1;
                          const h = Math.max(0.05, Math.min(1, nextSize * 2 / (1 + aspect)));
                          const w = Math.max(0.05, Math.min(1, h * aspect));
                          const cx = 0.5 + nextLr, cy = 0.5 + nextUd;
                          // allow off-screen placement (no [0,1-w] clamp): the frame just windows it
                          updateSelectedSequenceClip({ position: {
                            x: Number((cx - w / 2).toFixed(4)),
                            y: Number((cy - h / 2).toFixed(4)),
                            width: Number(w.toFixed(4)), height: Number(h.toFixed(4)) } });
                        } else {
                          updateSelectedSequenceClip({ transform: { scale: Number(nextSize.toFixed(4)), x: Number(nextLr.toFixed(4)), y: Number(nextUd.toFixed(4)) } });
                        }
                      };
                      return (
                        <div className="space-y-2 rounded-md border border-border p-2">
                          <div className="text-xs font-medium text-muted-foreground">映像のサイズ・位置（プレビュー上でドラッグも可）</div>
                          <label className="block text-[10px] text-muted-foreground">
                            サイズ {Math.round(size * 100)}%
                            <input type="range" min={isPip ? '0.05' : '0.2'} max={isPip ? '1' : '3'} step="0.01" value={size}
                              onChange={(e) => apply(Number(e.target.value), lr, ud)} className="w-full" />
                          </label>
                          <div className="grid grid-cols-2 gap-2">
                            <label className="flex flex-col gap-1 text-[10px] text-muted-foreground">
                              左右 {Math.round(lr * 100)}%
                              <input type="range" min="-2" max="2" step="0.01" value={lr}
                                onChange={(e) => apply(size, Number(e.target.value), ud)} />
                            </label>
                            <label className="flex flex-col gap-1 text-[10px] text-muted-foreground">
                              上下 {Math.round(ud * 100)}%
                              <input type="range" min="-2" max="2" step="0.01" value={ud}
                                onChange={(e) => apply(size, lr, Number(e.target.value))} />
                            </label>
                          </div>
                          {(
                            <div className="space-y-1">
                              <div className="text-[10px] text-muted-foreground">くり抜きの形</div>
                              <div className="grid grid-cols-3 gap-1">
                                {([['rect', '四角'], ['circle', '丸'], ['rounded', '写真風']] as const).map(([val, label]) => {
                                  const cur = (selectedSequenceClip.shape as string) || 'rect';
                                  return (
                                    <button key={val} type="button"
                                      className={`rounded px-1 py-1 text-[10px] ${cur === val ? 'bg-sky-500 text-white' : 'bg-background text-muted-foreground hover:bg-muted'}`}
                                      onClick={() => updateSelectedSequenceClip({ shape: val })}>
                                      {label}
                                    </button>
                                  );
                                })}
                              </div>
                              <p className="text-[9px] text-muted-foreground">人型のくり抜きは近日対応（人物の自動切り抜きにはAIが要るため）。</p>
                            </div>
                          )}
                          {(selectedSequenceClip.transform || isPip) ? (
                            <Button variant="ghost" size="sm" className="h-6 w-full text-[10px]"
                              onClick={() => updateSelectedSequenceClip(isPip ? { position: null } : { transform: null })}>
                              サイズ・位置をリセット
                            </Button>
                          ) : null}
                        </div>
                      );
                    })()
                  ) : null}
                  {selectedSequenceClip.asset_id && clipLanes.get(String(selectedSequenceClip.id))?.zone !== 'audio' ? (
                    (() => {
                      // Live crop uses dragCrop (local, cheap) while dragging; falls back to the saved
                      // value. onChange only touches local state + throttled native — NOT editSequence
                      // — so the heavy editor doesn't re-render per tick. Commit on release.
                      const clipId = String(selectedSequenceClip.id);
                      const cr = dragCrop || selectedSequenceClip.crop || { top: 0, bottom: 0, left: 0, right: 0 };
                      const commitCrop = () => {
                        if (dragCrop) {
                          updateSelectedSequenceClip({ crop: dragCrop });
                          setDragCrop(null);
                        }
                      };
                      return (
                        <div className="space-y-2 rounded-md border border-border p-2">
                          <div className="text-xs font-medium text-muted-foreground">クロップ（端を切り取る）</div>
                          <div className="grid grid-cols-2 gap-2">
                            {([['top', '上'], ['bottom', '下'], ['left', '左'], ['right', '右']] as const).map(([key, label]) => (
                              <label key={key} className="flex flex-col gap-1 text-[10px] text-muted-foreground">
                                {label} {Math.round((cr[key] ?? 0) * 100)}%
                                <input type="range" min="0" max="0.9" step="0.01" value={cr[key] ?? 0}
                                  onChange={(e) => {
                                    const next = { ...cr, [key]: Number(e.target.value) };
                                    setDragCrop(next);
                                    sendLiveCrop(clipId, next);
                                  }}
                                  onPointerUp={commitCrop}
                                  onPointerCancel={commitCrop}
                                  onBlur={commitCrop} />
                              </label>
                            ))}
                          </div>
                          {selectedSequenceClip.crop ? (
                            <Button variant="ghost" size="sm" className="h-6 w-full text-[10px]"
                              onClick={() => updateSelectedSequenceClip({ crop: null })}>クロップをリセット</Button>
                          ) : null}
                        </div>
                      );
                    })()
                  ) : null}
                  {(selectedSequenceClip.track === 'audio' || selectedSequenceClip.track === 'video' || selectedSequenceClip.track === 'overlay') && selectedSequenceClip.asset_id ? (
                    (() => {
                      const vol = selectedSequenceClip.volume ?? 1;
                      return (
                        <label className="block rounded-md border border-border p-2 text-[10px] text-muted-foreground">
                          音量 {Math.round(vol * 100)}%
                          <input type="range" min="0" max="2" step="0.05" value={vol}
                            onChange={(e) => updateSelectedSequenceClip({ volume: Number(e.target.value) })} className="w-full" />
                        </label>
                      );
                    })()
                  ) : null}
                  {(selectedSequenceClip.track === 'video' || selectedSequenceClip.track === 'overlay') && selectedSequenceClip.asset_id ? (
                    (() => {
                      const effects = selectedSequenceClip.effects || [];
                      const popout = effects.find((e) => e.type === 'popout') || null;
                      const intensity = (popout?.params?.intensity as string) || 'mid';
                      const shadow = (popout?.params?.shadow as boolean | undefined) ?? true;
                      const prep = popoutPreviews[selectedSequenceClip.id];
                      // Apply/remove on EVERY selected clip, but PER CLIP: each captures ITS OWN
                      // current position as the baked card box and keeps its own other effects
                      // (a shared patch would bake every card at the primary clip's box). The
                      // auto-scheduler then bakes the needy clips one by one (progress bar each).
                      const setPopout = (patch: Record<string, unknown> | null) => {
                        const ids = new Set(
                          selectedSequenceClipIds.length > 0
                            ? selectedSequenceClipIds
                            : selectedSequenceClipId ? [selectedSequenceClipId] : []);
                        setEditSequence((current) => {
                          if (!current) return current;
                          const tracks = (current.tracks || []).map((track) => ({
                            ...track,
                            clips: (track.clips || []).map((c) => {
                              if (!ids.has(String(c.id))) return c;
                              if (c.track !== 'video' && c.track !== 'overlay') return c;
                              if (!c.asset_id) return c;
                              const own = (c.effects || []).filter((e) => e.type !== 'popout');
                              const cur = (c.effects || []).find((e) => e.type === 'popout');
                              if (patch === null) {
                                // remove: drop the effect, put the clip back at its card box (a normal wipe)
                                const box = cur?.params?.box as Box | undefined;
                                return { ...c, effects: own.length ? own : null, ...(box ? { position: box, crop: null } : {}) };
                              }
                              // The card box a pop-out is baked with = THIS clip's current position at
                              // apply (captured once into params.box). On FIRST apply the clip becomes a
                              // full-frame alpha overlay the user then moves/scales/crops; a later param
                              // tweak must NOT reset that display position.
                              const box = (cur?.params?.box as Box | undefined) || c.position || POPOUT_DEFAULT_BOX;
                              const next: ClipEffect = { type: 'popout', params: { intensity, shadow, box, ...(cur?.params || {}), ...patch } };
                              return { ...c, effects: [...own, next], ...(cur ? {} : { position: POPOUT_FULL_FRAME, crop: null }) };
                            }),
                          }));
                          return { ...current, tracks };
                        });
                        // removal leaves no bake to do; applying is picked up by the auto-scheduler,
                        // which prioritizes the clip under the playhead and runs serially.
                        if (patch === null) {
                          setPopoutPreviews((m) => { const n = { ...m }; ids.forEach((id) => delete n[id]); return n; });
                        }
                      };
                      return (
                        <div className="space-y-2 rounded-md border border-border p-2">
                          <div className="text-xs font-medium text-muted-foreground">エフェクト</div>
                          <div className="grid grid-cols-2 gap-1">
                            <button type="button"
                              className={`rounded px-1 py-1 text-[10px] ${!popout ? 'bg-sky-500 text-white' : 'bg-background text-muted-foreground hover:bg-muted'}`}
                              onClick={() => setPopout(null)}>なし</button>
                            <button type="button"
                              className={`rounded px-1 py-1 text-[10px] ${popout ? 'bg-sky-500 text-white' : 'bg-background text-muted-foreground hover:bg-muted'}`}
                              onClick={() => setPopout({})}>飛び出し</button>
                          </div>
                          {popout ? (
                            <div className="space-y-1">
                              {prep?.preparing ? (
                                <div className="space-y-1">
                                  <p className="text-[10px] text-amber-500">生成中… {Math.max(0, Math.min(100, prep.progress ?? 0))}%（人物を切り抜いています）</p>
                                  <div className="h-1 w-full overflow-hidden rounded bg-muted">
                                    <div className="h-full rounded bg-amber-500 transition-[width] duration-500" style={{ width: `${Math.max(0, Math.min(100, prep.progress ?? 0))}%` }} />
                                  </div>
                                </div>
                              ) : prep?.error ? (
                                <div className="flex items-center gap-2">
                                  <p className="text-[10px] text-red-500">{prep.error}</p>
                                  <button type="button" className="rounded bg-background px-1 py-0.5 text-[10px] text-muted-foreground hover:bg-muted"
                                    onClick={() => preparePopout(selectedSequenceClip)}>再試行</button>
                                </div>
                              ) : prep?.url ? (
                                <p className="text-[10px] text-emerald-500">飛び出し適用済み</p>
                              ) : null}
                              <p className="text-[9px] text-muted-foreground">人物を切り抜いてカードの上辺から飛び出させます。トリム・分割・移動は待ちなしで編集できます（大きく尺を伸ばした時だけ自動で作り直します）。</p>
                            </div>
                          ) : null}
                        </div>
                      );
                    })()
                  ) : null}
                  {!isSceneClip(selectedSequenceClip) && (selectedSequenceClip.track === 'caption' || typeof selectedSequenceClip.text === 'string') ? (
                    <>
                      <Textarea
                        value={selectedSequenceClip.text || ''}
                        onChange={e => editCaptionText(e.target.value)}
                        onFocus={e => { setInlineCaption(null); selectWords(e.currentTarget); }}
                        onSelect={e => selectWords(e.currentTarget)}
                        onPointerUp={e => selectWords(e.currentTarget)}
                        onKeyUp={e => selectWords(e.currentTarget)}
                        onBlur={e => {
                          if ((e.relatedTarget as Element | null)?.closest('[data-caption-design]')) {
                            setWordSelection({ id: selectedSequenceClip.id, s: e.currentTarget.selectionStart, e: e.currentTarget.selectionEnd });
                          }
                        }}
                        rows={3}
                        placeholder="テロップ本文"
                      />
                      {(() => {
                        const st = selectedSequenceClip.style || {};
                        const letters = { ...st, ...selectedWordLook };
                        const size = (st.fontSize ?? 1) * (selectedWordLook?.scale ?? 1);
                        const setStyle = (patch: Partial<CaptionStyle>) =>
                          updateSelectedSequenceClip({ style: { ...st, ...patch } });
                        return (
                          <div data-caption-design className="space-y-2 rounded-md border border-border p-2">
                            <div className="text-xs font-medium text-muted-foreground">テロップのデザイン</div>
                            <style>{CAPTION_FONT_FACE_CSS}</style>
                            <div className="space-y-1">
                              <div className="text-[10px] text-muted-foreground">プリセット（クリックで適用・プレビュー＝書き出しと同じ見た目）</div>
                              <div className="grid grid-cols-4 gap-1">
                                {CAPTION_DESIGN_PRESETS.map((p) => {
                                  const d = p.design;
                                  const fnt = captionFont(d.font);
                                  const active = captionMatchesPreset(st, d);
                                  return (
                                    <button
                                      key={p.id}
                                      type="button"
                                      title={`${p.label}${d.animation && d.animation !== 'none' ? '（動き）' : ''}`}
                                      onClick={() => updateSelectedSequenceClip({
                                        // Apply the preset's LOOK but keep the user's manual LAYOUT
                                        // (size / position / nudge) — changing the design shouldn't
                                        // reset where/how big the caption is.
                                        style: {
                                          ...d,
                                          ...(st.fontSize !== undefined ? { fontSize: st.fontSize } : {}),
                                          ...(st.position !== undefined ? { position: st.position } : {}),
                                          ...(st.x !== undefined ? { x: st.x } : {}),
                                          ...(st.y !== undefined ? { y: st.y } : {}),
                                        },
                                      })}
                                      className={`flex flex-col items-center gap-0.5 rounded-md border px-1 py-1.5 transition ${active ? 'border-sky-500 bg-sky-500/10' : 'border-border hover:border-sky-400/60'}`}
                                    >
                                      <span
                                        className="leading-none"
                                        style={{
                                          fontFamily: `${fnt.css}, sans-serif`,
                                          fontWeight: fnt.weight,
                                          fontSize: '0.95rem',
                                          WebkitTextStroke: `${0.5 * (d.outlineWidth ?? 1)}px ${d.outlineColor || '#000'}`,
                                          paintOrder: 'stroke fill',
                                          ...(d.bg ? { background: d.bg.color || '#000', padding: '1px 3px' } : {}),
                                          ...(d.skew ? { display: 'inline-block', transform: `skewX(${d.skew}deg)` } : {}),
                                          ...(d.gradient
                                            ? { backgroundImage: `linear-gradient(180deg, ${d.gradient[0]}, ${d.gradient[1]})`, WebkitBackgroundClip: 'text', backgroundClip: 'text', color: 'transparent' }
                                            : { color: d.color || '#fff' }),
                                        }}
                                      >
                                        あA
                                      </span>
                                      <span className="text-[8px] leading-tight text-muted-foreground">{p.label}</span>
                                    </button>
                                  );
                                })}
                              </div>
                              <Button
                                variant="outline"
                                size="sm"
                                className="h-6 w-full text-[10px]"
                                disabled={!st || Object.keys(st).length === 0}
                                onClick={() => {
                                  const capIds = new Set(
                                    allSequenceClips
                                      .filter((c) => c.track === 'caption' || typeof c.text === 'string')
                                      .map((c) => String(c.id)),
                                  );
                                  if (st && Object.keys(st).length > 0) updateSequenceClips(capIds, { style: { ...st } });
                                }}
                              >
                                この見た目を全テロップに適用
                              </Button>
                            </div>
                            <details className="rounded border p-2">
                              <summary className="cursor-pointer text-xs">太い見出し書体を見比べる</summary>
                              <AdobeFontChoices headingsOnly text={selectedSequenceClip.text || ''} selected={String(letters.font || '')}
                                onSelect={font => setCaptionLetters({ font })}/>
                            </details>
                            <div className="grid grid-cols-2 gap-2">
                              <label className="flex flex-col gap-0.5 text-[10px] text-muted-foreground">
                                フォント
                                <select
                                  value={(letters.font as CaptionFontId) || 'noto-sans'}
                                  onChange={(e) => setCaptionLetters({ font: e.target.value as CaptionFontId })}
                                  className="h-7 rounded-md border border-input bg-background px-1 text-xs text-foreground"
                                >
                                  {(Object.keys(CAPTION_FONTS) as CaptionFontId[]).filter(id => !isRetiredFont(id) || id === st.font).map((id) => (
                                    <option key={id} value={id}>{CAPTION_FONTS[id].label}</option>
                                  ))}
                                </select>
                              </label>
                              <label className="flex flex-col gap-0.5 text-[10px] text-muted-foreground">
                                動き
                                <select
                                  value={st.animation || 'none'}
                                  onChange={(e) => setStyle({ animation: e.target.value as CaptionAnimation })}
                                  className="h-7 rounded-md border border-input bg-background px-1 text-xs text-foreground"
                                >
                                  {CAPTION_ANIM_OPTIONS.map((o) => (
                                    <option key={o.value} value={o.value}>{o.label}</option>
                                  ))}
                                </select>
                              </label>
                            </div>
                            {st.animation === 'karaoke' ? (
                              <label className="flex items-center justify-between text-[10px] text-muted-foreground">
                                ハイライト色（喋っている単語）
                                <input
                                  type="color"
                                  value={st.highlightColor || '#ff3b6b'}
                                  onChange={(e) => setStyle({ highlightColor: e.target.value })}
                                  className="h-6 w-8 rounded border border-input bg-background"
                                />
                              </label>
                            ) : null}
                            {st.animation === 'karaoke' || st.animation === 'typewriter' ? (
                              <div className="text-[9px] text-muted-foreground">🔊 実際の声に自動で追従します</div>
                            ) : null}
                            <div className="flex items-center gap-3 text-[10px] text-muted-foreground">
                              <label className="flex items-center gap-1">
                                <input
                                  type="checkbox"
                                  checked={!!st.bg}
                                  onChange={(e) => setStyle({ bg: e.target.checked ? { color: st.bg?.color || '#000000', opacity: st.bg?.opacity ?? 0.6, radius: 0.18, padX: 0.45, padY: 0.16 } : undefined })}
                                />
                                背景箱
                              </label>
                              {st.bg ? (
                                <input
                                  type="color"
                                  value={st.bg.color || '#000000'}
                                  onChange={(e) => setStyle({ bg: { ...st.bg, color: e.target.value } })}
                                  className="h-5 w-7 rounded border border-input bg-background"
                                />
                              ) : null}
                              <label className="flex items-center gap-1">
                                <input
                                  type="checkbox"
                                  checked={!!st.shadow}
                                  onChange={(e) => setStyle({ shadow: e.target.checked ? { color: 'rgba(0,0,0,0.55)', blur: 16, dy: 6 } : undefined })}
                                />
                                影
                              </label>
                            </div>
                            {activeWords && <WordSelection text={selectedSequenceClip.text || ''} range={activeWords} clear={exitCaptionEdit} />}
                            <div className="grid grid-cols-2 gap-2">
                              <label className="flex items-center gap-2 text-xs">
                                文字色
                                <input
                                  type="color"
                                  value={(activeWords && selectedWordLook?.color) || st.color || '#ffffff'}
                                  onChange={(e) => setCaptionLetters({ color: e.target.value }, { color: e.target.value, gradient: undefined })}
                                  className="h-6 w-8 rounded border border-input bg-background"
                                />
                              </label>
                              <label className="flex items-center gap-2 text-xs">
                                フチ色
                                <input
                                  type="color"
                                  value={letters.outlineColor || '#000000'}
                                  onChange={(e) => setCaptionLetters({ outlineColor: e.target.value })}
                                  className="h-6 w-8 rounded border border-input bg-background"
                                />
                              </label>
                            </div>
                            <label className="block text-xs">
                              大きさ {Math.round(size * 100)}%
                              <input
                                type="range"
                                min="0"
                                max="2.5"
                                step="0.05"
                                value={size}
                                onChange={(e) => setCaptionLetters({ scale: Number(e.target.value) / (st.fontSize || 1) }, { fontSize: Number(e.target.value) })}
                                className="w-full"
                              />
                            </label>
                            <label className="block text-xs">
                              横幅 {Math.round((st.maxWidth ?? 0.88) * 100)}%
                              <input
                                type="range"
                                min="0.05"
                                max="1.5"
                                step="0.01"
                                value={st.maxWidth ?? 0.88}
                                onChange={(e) => setStyle({ maxWidth: Number(e.target.value) })}
                                className="w-full"
                              />
                            </label>
                            <div className="flex items-center gap-1 text-xs">
                              <span className="mr-1">文字揃え</span>
                              {(['left', 'center', 'right'] as const).map((align) => (
                                <button
                                  key={align}
                                  type="button"
                                  onClick={() => setStyle({ textAlign: align })}
                                  className={`rounded border px-2 py-1 ${(st.textAlign ?? 'center') === align ? 'bg-accent' : 'bg-background'}`}
                                >
                                  {align === 'left' ? '左' : align === 'center' ? '中央' : '右'}
                                </button>
                              ))}
                            </div>
                            <label className="block text-xs">
                              フチの太さ {Math.round((letters.outlineWidth ?? 1) * 100)}%
                              <input
                                type="range"
                                min="0"
                                max="3"
                                step="0.25"
                                value={letters.outlineWidth ?? 1}
                                onChange={(e) => setCaptionLetters({ outlineWidth: Number(e.target.value) })}
                                className="w-full"
                              />
                            </label>
                            <label className="block text-xs">
                              フチの濃さ {Math.round((letters.outlineOpacity ?? 1) * 100)}%
                              <input
                                type="range" min="0" max="1" step="0.01"
                                value={letters.outlineOpacity ?? 1}
                                onChange={(e) => setCaptionLetters({ outlineOpacity: Number(e.target.value) })}
                                className="w-full"
                              />
                            </label>
                            <div className="flex items-center gap-2">
                              <label className="flex items-center gap-1 text-xs">
                                <input
                                  type="checkbox"
                                  checked={letters.bold !== false}
                                  onChange={(e) => setCaptionLetters({ bold: e.target.checked })}
                                />
                                太字
                              </label>
                            </div>
                            <div className="grid grid-cols-2 gap-2">
                              <label className="flex flex-col gap-1 text-[10px] text-muted-foreground">
                                左右 {Math.round((st.x ?? 0) * 100)}%
                                <input type="range" min="-0.3" max="0.3" step="0.01" value={st.x ?? 0}
                                  onChange={(e) => setStyle({ x: Number(e.target.value) })} />
                              </label>
                              <label className="flex flex-col gap-1 text-[10px] text-muted-foreground">
                                上下 {Math.round((st.y ?? 0.08) * 100)}%（下0〜上92）
                                <input type="range" min="0" max="0.92" step="0.01" value={st.y ?? 0.08}
                                  onChange={(e) => setStyle({ y: Number(e.target.value) })} />
                              </label>
                            </div>
                            {selectedSequenceClip.style ? (
                              <Button
                                variant="ghost"
                                size="sm"
                                className="h-6 w-full text-[10px]"
                                onClick={() => updateSelectedSequenceClip({ style: null })}
                              >
                                デザインをリセット
                              </Button>
                            ) : null}
                          </div>
                        );
                      })()}
                    </>
                  ) : null}
                  <p className="pt-1 text-[10px] text-muted-foreground">
                    クリップを掴んで左右で移動、端でトリミング、上下の段へドラッグで重ね順（レイヤー）を変更。Deleteで削除。
                  </p>
                </div>
              )}
            </aside>
            ) : null}
            </div>

            <div
              className={`h-1.5 shrink-0 cursor-row-resize bg-border hover:bg-primary ${compact ? 'hidden' : ''}`}
              onPointerDown={(event) => {
                event.preventDefault();
                setTimelineResizeStart({ clientY: event.clientY, height: timelineHeight });
              }}
              title="ドラッグしてタイムラインの高さを調整"
            />

            <div className={`relative flex shrink-0 flex-col border-t border-neutral-800 bg-background ${compact ? 'p-1.5' : 'p-3'}`} style={{ height: compact ? 150 : timelineHeight }}>
              {envatoOpen && roomId && contentId && <EnvatoShelf assets={sequenceAssets || []} close={() => setEnvatoOpen(false)} submit={async (note, name) => {
                const ann: ReviewAnnotation = {id: makeId(), kind: 'note', intent: 'generate', label: name, note, start: liveTimeRef.current, data: {}};
                setAnnotations(prev => [...prev, ann]);
                const sent = await sendInstruction(ann);
                if (!sent) setAnnotations(prev => prev.filter(a => a.id !== ann.id));
                return sent;
              }} />}
              {sfxOpen && roomId ? <SfxPanel roomId={roomId} onAdd={(it) => void addSfx(it, liveTimeRef.current)} onClose={() => setSfxOpen(false)} /> : null}
              {compact ? <style>{'[data-editor-toolbar] > *:not([data-keep]) { display: none !important; }'}</style> : null}
              <div className="flex shrink-0 flex-wrap items-center gap-2" data-editor-toolbar>
                <Button variant={tool === 'select' ? 'default' : 'outline'} size="sm" title="選択・移動" onClick={() => setTool('select')}>
                  <MousePointer2 className="h-4 w-4" />
                  <span className="hidden sm:inline">選択</span>
                </Button>
                <Button variant={tool === 'freehand' ? 'default' : 'outline'} size="sm" title="ペン：プレビューに線や丸を描いて、言葉を足して送る。ダンには描いた線ごとその場面の絵が届く" onClick={() => setTool('freehand')}>
                  <Pencil className="h-4 w-4" />
                  <span className="hidden sm:inline">ペン</span>
                </Button>
                <Button variant={tool === 'rect' ? 'default' : 'outline'} size="sm" title="枠：囲んだ範囲をぼかす、または囲んだ範囲についてダンに指示する" onClick={() => setTool('rect')}>
                  <Square className="h-4 w-4" />
                  <span className="hidden sm:inline">枠</span>
                </Button>
                <Button
                  variant="outline"
                  size="sm"
                  className="shrink-0"
                  title="素材の枠：再生位置に5秒の枠を置く。枠の長さに合う映像を、ダンが素材から探して入れるか、AIで作る"
                  onClick={addAiClip}
                >
                  + 素材の枠
                </Button>
                {roomId && contentId && <Button data-keep variant="outline" size="sm" onClick={() => setEnvatoOpen(true)}>Envatoの部品</Button>}
                <Button
                  variant={sfxOpen ? 'default' : 'outline'}
                  size="sm"
                  className="shrink-0"
                  title="効果音の一覧。押すと再生位置に入る・タイムラインの音の段へ引きずっても入る"
                  onClick={() => setSfxOpen((v) => !v)}
                >
                  <Music2 className="h-4 w-4" />
                  <span className="hidden sm:inline">効果音</span>
                </Button>
                <div className="ml-auto flex shrink-0 items-center overflow-hidden rounded-md border border-border" role="group" aria-label="タイムラインの道具">
                  {([
                    ['select', '選択', 'V', '選択（V）：クリップを動かす・端を引いて長さを変える'],
                    ['razor', '切る', 'C', '切る（C）：クリップを押した所で切る。Shift を押しながら押すと、その時刻の全部の段を切る'],
                    ['roll', 'ロール', 'N', 'ロール（N）：つなぎ目を引くと、前のクリップの終わりと後ろのクリップの頭が一緒に動く（全体の長さは変わらない）'],
                    ['slip', 'スリップ', 'Y', 'スリップ（Y）：クリップを横に引くと、置き場所と長さはそのままで中身（使う区間）だけがずれる'],
                    ['slide', 'スライド', 'U', 'スライド（U）：クリップを横に引くと、前後のクリップが伸び縮みして、隙間も重なりも作らずに動く'],
                  ] as const).map(([id, label, key, title]) => (
                    <button
                      key={id}
                      type="button"
                      data-tool-button={id}
                      aria-pressed={timelineTool === id}
                      title={title}
                      onClick={() => setTimelineTool(id)}
                      className={`h-7 px-1.5 text-[11px] leading-none ${timelineTool === id ? 'bg-primary text-primary-foreground' : 'hover:bg-muted'}`}
                    >
                      {label}<span className="ml-0.5 hidden opacity-60 2xl:inline">{key}</span>
                    </button>
                  ))}
                </div>
                <Button
                  variant="ghost"
                  size="sm"
                  className="h-7 px-2 text-xs"
                  data-lane-scale={laneScale}
                  title="段の高さ（押すたびに 1倍→1.5倍→2倍）"
                  onClick={() => setLaneScale((v) => (v === 1 ? 1.5 : v === 1.5 ? 2 : 1))}
                >
                  ↕ {laneScale}倍
                </Button>
                <Button
                  variant={keysOpen ? 'default' : 'ghost'}
                  size="sm"
                  className="h-7 px-2 text-xs"
                  data-keys-help
                  title="キーと操作の一覧"
                  onClick={() => setKeysOpen((v) => !v)}
                >
                  ⌨ 操作
                </Button>
                <Button
                  variant={snapEnabled ? 'default' : 'outline'}
                  size="sm"
                  className="h-7 px-2 text-xs"
                  title={snapEnabled ? 'マグネット ON：クリップ端・赤線・再生ヘッドがつなぎ目に吸着。クリックでOFF（自由移動）' : 'マグネット OFF：自由に動かせます。クリックでON（吸着）'}
                  onClick={() => setSnapEnabled((v) => !v)}
                >
                  {snapEnabled ? '🧲 マグネット' : '🧲 OFF'}
                </Button>
                <Button
                  variant={rippleOn ? 'default' : 'outline'}
                  size="sm"
                  className="h-7 px-2 text-xs"
                  data-ripple-toggle={rippleOn ? 'on' : 'off'}
                  title={rippleOn
                    ? '詰める ON：一番下の映像の段（メイン）のクリップを縮める・伸ばす・消すと、後ろの全部の段（字幕・BGM・モザイク）も一緒に詰まる。真ん中をつかんで横に動かすと、クリップの間に割り込んで並べ替え（何本か選べばまとめて）。メインの映像を貼る・複製する・Alt で引きずって写すと割り込む。Q＝頭から赤線まで切って詰める／W＝赤線から終わりまで切って詰める。メインの何もない所を右クリックで隙間を詰める。クリックでOFF'
                    : '詰める OFF：動かす・縮めると隙間が残る。重なる所は空いている段へ逃がす。クリックでON'}
                  onClick={() => setRippleOn((v) => !v)}
                >
                  {rippleOn ? '⇤ 詰める' : '⇤ 詰めない'}
                </Button>
                <Button
                  variant={linkAV ? 'default' : 'outline'}
                  size="sm"
                  className="h-7 px-2 text-xs"
                  title={linkAV ? '映像と音声をリンク中（クリップを一緒に動かす）。クリックで解除' : '映像と音声のリンクは解除中。クリックでリンク'}
                  onClick={() => setLinkAV((v) => !v)}
                >
                  {linkAV ? '🔗 A/Vリンク' : '🔓 A/V個別'}
                </Button>
                <Button
                  variant="ghost"
                  size="sm"
                  className="h-7 px-2 text-xs"
                  title="映像の段を追加"
                  onClick={() => setExtraLanes((s) => ({ ...s, visual: s.visual + 1 }))}
                >
                  + 映像段
                </Button>
                <Button
                  variant="ghost"
                  size="sm"
                  className="h-7 px-2 text-xs"
                  title="音声の段を追加"
                  onClick={() => setExtraLanes((s) => ({ ...s, audio: s.audio + 1 }))}
                >
                  + 音声段
                </Button>
                <Button
                  variant="outline"
                  size="sm"
                  className="h-7 w-7 p-0"
                  data-keep
                  title={playing ? '一時停止 (Space・K)' : '再生 (Space)・倍速 (L)'}
                  onClick={() => { setPlayRate(1); setPlaying((p) => !p); }}
                >
                  {playing ? <Pause className="h-4 w-4" /> : <Play className="h-4 w-4" />}
                </Button>
                <Button
                  variant="outline"
                  size="sm"
                  className="h-7 w-7 p-0"
                  title="再生ヘッドで分割 (S)"
                  onClick={splitAtPlayhead}
                >
                  <Scissors className="h-4 w-4" />
                </Button>
                <Button
                  variant="outline"
                  size="sm"
                  className="h-7 w-7 p-0"
                  data-keep
                  title="プレビューを全画面 (P)"
                  onClick={togglePreviewFullscreen}
                >
                  <Maximize2 className="h-4 w-4" />
                </Button>
                <div data-keep className="flex shrink-0 items-center gap-1" title={`タイムラインの拡大率 ${Math.round(timelineZoom * 100)}%（左端＝全体表示・＋／－キーでも変わる）`}>
                  <ZoomSlider
                    zoom={timelineZoom}
                    max={maxTimelineZoom}
                    preview={zoomPreview}
                    onZoom={(value, now) => requestZoom(zoomStep(value, maxTimelineZoom), now)}
                    onRelease={commitZoom}
                  />
                </div>
                <div data-keep className="shrink-0 whitespace-nowrap text-sm tabular-nums text-muted-foreground">
                  <span ref={timeReadoutRef}>{fmtTime(currentTime)}</span> / {fmtTime(contentDuration)}
                </div>
              </div>
              {keysOpen ? (
                <div data-keys-panel className="mt-2 max-h-[45%] shrink-0 overflow-auto rounded-md border border-border bg-muted/40 p-2 text-xs">
                  <div className="mb-1 flex items-center justify-between">
                    <span className="font-medium">キーと操作（Mac は Ctrl を ⌘、Alt を Option）</span>
                    <button type="button" className="text-muted-foreground hover:text-foreground" onClick={() => setKeysOpen(false)} aria-label="閉じる">×</button>
                  </div>
                  <div className="grid grid-cols-1 gap-x-6 gap-y-0.5 sm:grid-cols-2 lg:grid-cols-3">
                    {([
                      ['動かす', 'クリップの真ん中を引く。重なる所は空いている段へ逃げる（下の物は消えない）'],
                      ['上書き', '引く間 Ctrl を押す（重なった相手を切り詰める）'],
                      ['段を増やす', '一番上の段より上（目盛りの所）・一番下より下へ引く'],
                      ['並べ替え', '詰める ON でメインのクリップを横へ（何本か選べばまとめて）'],
                      ['写して割り込む', 'Alt を押しながら引く'],
                      ['コピー・切り取り', 'Ctrl+C／Ctrl+X'],
                      ['貼り付け', 'Ctrl+V（メインの映像は赤線に割り込む）'],
                      ['割り込み／上書きで貼る', 'Ctrl+Shift+V／Ctrl+Alt+V'],
                      ['複製', 'Ctrl+D'],
                      ['切る', 'S（赤線で）・道具の「切る」C'],
                      ['頭・終わりを切って詰める', 'Q／W'],
                      ['消す／消して詰める', 'Delete／Shift+Delete'],
                      ['道具', 'V 選択・C 切る・N ロール・Y スリップ・U スライド・Esc で選択'],
                      ['前後のつなぎ目へ', '↑／↓'],
                      ['1コマ・10コマ進む', '←→／Shift+←→'],
                      ['クリップを1コマ動かす', 'Alt+←→（Shift で10コマ）'],
                      ['クリップを上下の段へ', 'Alt+↑↓'],
                      ['赤線から後ろを選ぶ', 'A（前は Shift+A、全部は Ctrl+A）'],
                      ['映像と音声をつなぐ・外す', 'Ctrl+L'],
                      ['囲んで選ぶ', '右ボタンで引く'],
                      ['再生・止める・倍速', 'Space・K・L'],
                      ['先頭・最後', 'Home／End'],
                      ['拡大・縮小・全体', '＋／－／\\'],
                      ['元に戻す・やり直す', 'Ctrl+Z／Ctrl+Shift+Z'],
                      ['段の鍵', '段の名前の横の錠前'],
                    ] as const).map(([what, how]) => (
                      <div key={what} className="flex gap-2"><span className="w-[9.5em] shrink-0 text-muted-foreground">{what}</span><span>{how}</span></div>
                    ))}
                  </div>
                </div>
              ) : null}
              {openNoteKey ? (
                <div className="mt-2 flex shrink-0 items-start gap-2 rounded-md border border-border bg-muted/40 p-2 text-xs">
                  <span className="flex-1 whitespace-pre-wrap">{openNoteKey}</span>
                  <button type="button" className="shrink-0 text-muted-foreground hover:text-foreground" onClick={() => setOpenNoteKey(null)} aria-label="閉じる">
                    ×
                  </button>
                </div>
              ) : null}
              <div ref={timelineScrollRef} className={`mt-3 min-h-0 flex-1 overflow-auto rounded-md border border-border bg-muted/40 p-2`}>
                <div className="flex gap-x-2 text-[11px]">
                  {/* 段の名前は横に動かしても左に残す（2026-11-13 拡大して右へ動かすと「映像3」などが消えていた） */}
                  <div ref={laneLabelColRef} className="relative z-30 flex w-[100px] shrink-0 flex-col bg-background will-change-transform">
                    <div className="sticky top-0 z-20 mb-1 h-5 shrink-0 bg-background" />
                    {timelineLanes.map((lane, i) => (
                      <div
                        key={lane.key}
                        className="flex items-center justify-end gap-1 pr-1 text-right font-medium text-muted-foreground"
                        style={{ height: lane.height, marginTop: i === 0 ? 0 : timelineLanes[i - 1].zone !== lane.zone ? 14 : 4 }}
                      >
                        <span className={`truncate ${laneSwitchedOff(laneSwitches, lane.key) ? 'opacity-40' : ''}`}>{lane.label}</span>
                        {(() => {
                          const locked = lockedLanes.has(lane.key);
                          const title = locked ? 'この段の鍵を外す' : 'この段に鍵を掛ける（クリップを選べない・動かせない・消せない）';
                          return (
                            <button
                              type="button"
                              data-lane-lock={lane.key}
                              aria-pressed={locked}
                              title={title}
                              aria-label={title}
                              onClick={() => toggleLaneLock(lane.key)}
                              className={`flex h-5 w-5 shrink-0 items-center justify-center rounded hover:bg-muted ${locked ? 'text-amber-500' : 'text-muted-foreground/50 hover:text-foreground'}`}
                            >
                              {locked ? <Lock className="h-3.5 w-3.5" /> : <LockOpen className="h-3.5 w-3.5" />}
                            </button>
                          );
                        })()}
                        {(() => {
                          const off = laneSwitchedOff(laneSwitches, lane.key);
                          const visual = lane.zone === 'visual';
                          const Icon = visual ? (off ? EyeOff : Eye) : (off ? VolumeX : Volume2);
                          const title = visual ? (off ? 'この段を表示する' : 'この段を隠す（プレビュー・書き出しに出さない）') : (off ? 'この段の音を出す' : 'この段の音を消す');
                          return (
                            <button
                              type="button"
                              data-lane-switch={lane.key}
                              aria-pressed={off}
                              title={title}
                              aria-label={title}
                              onClick={() => toggleLaneSwitch(lane.key)}
                              className={`flex h-5 w-5 shrink-0 items-center justify-center rounded hover:bg-muted ${off ? 'text-destructive' : 'text-muted-foreground/70 hover:text-foreground'}`}
                            >
                              <Icon className="h-3.5 w-3.5" />
                            </button>
                          );
                        })()}
                      </div>
                    ))}
                  </div>
                  <div className="min-w-0 flex-1">
                    <div className="sticky top-0 z-20 mb-1">
                      <TimelineRuler
                        scrollRef={timelineScrollRef}
                        trackRef={timelineRef}
                        headRef={playheadHeadRef}
                        duration={timelineDuration || 0}
                        zoom={timelineZoom}
                        zoomPreview={zoomPreview}
                        fps={fps}
                        onScrubStart={beginScrub}
                      />
                    </div>
                    <div
                      ref={timelineRef}
                      data-timeline-tool={timelineTool}
                      className={`relative ${timelineTool === 'razor' ? '[&_[data-clip-id]]:!cursor-crosshair [&_[data-clip-id]_*]:!cursor-crosshair'
                        : timelineTool === 'slip' || timelineTool === 'slide' ? '[&_[data-clip-id]]:!cursor-col-resize [&_[data-clip-id]_*]:!cursor-col-resize' : ''}`}
                      style={timelineTrackStyle}
                      onPointerDownCapture={(event) => {
                        if (event.button !== 2) return; // right button starts a rubber-band select
                        event.preventDefault();
                        event.stopPropagation();
                        rightDragRef.current = false; // becomes true only once it moves >5px
                        marqueeStartRef.current = { x: event.clientX, y: event.clientY };
                        setMarquee({ x0: event.clientX, y0: event.clientY, x1: event.clientX, y1: event.clientY });
                      }}
                      onContextMenu={(event) => event.preventDefault()}
                    >
                      {lanesView}
                      {/* 位置は placePlayhead が transform で直接動かす（自分だけの層で動くので、クリップを描き直さない） */}
                      <div
                        ref={playheadBarRef}
                        data-playhead-bar
                        className="pointer-events-none absolute left-0 top-0 bottom-0 z-10 w-px bg-destructive"
                        style={{ willChange: 'transform' }}
                      />
                    </div>
                  </div>
                </div>
              </div>
            </div>
          </div>

        </div>
      </main>
    </div>
  );
}
