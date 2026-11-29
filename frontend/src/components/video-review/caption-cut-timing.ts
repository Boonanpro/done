// Re-project each reveal through the same source audio before and after a cut.
// Use the drag-start sequence on every pointer move. Undo and remote snapshots
// already contain the resulting times and do not need another projection.
import type { RClip, RSeq } from './ripple-edit';

type Cue = { clip: string; asset: string; time: number };
type Word = { text: string; start: number; end?: number | null; sourceCue?: Cue; timelineTimed?: boolean };
const round = (n: number) => Math.round(n * 1000) / 1000;
const speed = (c: RClip) => Number(c.speed) > 0 ? Number(c.speed) : 1;
const sourceTime = (c: RClip, t: number) => Number(c.source_start || 0) + (t - c.timeline_start) * speed(c);
const timelineTime = (c: RClip, t: number) => c.timeline_start + (t - Number(c.source_start || 0)) / speed(c);
const spells = (s: Word[]) => s.map(w => w.text).join('');

function index(seq: RSeq) {
  const clips = new Map<string, RClip>();
  const byWords = new Map<unknown, RClip>();
  const media = new Map<string, RClip[]>();
  const voices: RClip[] = [];
  const audio = new Set<string>();
  for (const track of seq.tracks || []) {
    for (const c of track.clips || []) {
      clips.set(c.id, c);
      if (c.words) byWords.set(c.words, c);
      if (!c.asset_id || !['audio', 'video'].includes(track.type || '') ||
          c.kind === 'image' || track.muted || c.muted || c.volume === 0 ||
          ['music', 'bgm', 'sfx'].includes(String(c.role)) ||
          !(Number(c.source_end) > Number(c.source_start || 0))) continue;
      const bucket = media.get(String(c.asset_id)) || [];
      media.set(String(c.asset_id), bucket);
      bucket.push(c);
      voices.push(c);
      if (track.type === 'audio') audio.add(c.id);
    }
  }
  const priority = (c: RClip) => c.role === 'voice' || c.role === 'dialogue' ? 0 : audio.has(c.id) ? 1 : 2;
  voices.sort((a, b) => priority(a) - priority(b));
  return { clips, byWords, media, voices, audio };
}

function anchor(at: number, idx: ReturnType<typeof index>, link: unknown): Cue | undefined {
  let first: RClip | undefined;
  for (const c of idx.voices) {
    if (at < c.timeline_start || at >= c.timeline_end) continue;
    first ??= c;
    if (!link || c.link_id === link) {
      first = c;
      break;
    }
  }
  return first && { clip: first.id, asset: String(first.asset_id), time: round(sourceTime(first, at)) };
}

function project(cue: Cue, idx: ReturnType<typeof index>, expected: number, copy: boolean) {
  const hosts = idx.media.get(cue.asset) || [];
  const original = idx.clips.get(cue.clip);
  const originalIsAudio = idx.audio.has(cue.clip);
  const contains = (c: RClip) => cue.time >= Number(c.source_start || 0) - 0.0005 && cue.time < Number(c.source_end) - 0.0005;
  if (!copy && original && original.asset_id === cue.asset && contains(original)) return original;
  // The old host may have been split. Repeated uses of the recording must not
  // steal a cue from the retained side or a newly pasted copy.
  let best: RClip | undefined;
  let dist = Infinity;
  for (const c of hosts) {
    if (!contains(c) || (original && originalIsAudio !== idx.audio.has(c.id))) continue;
    const d = Math.abs(timelineTime(c, cue.time) - expected);
    if (d < dist) { best = c; dist = d; }
  }
  if (best && (best.id.split('__')[0] === cue.clip.split('__')[0] || copy || dist < 0.05)) return best;
  return original?.asset_id === cue.asset ? original : undefined;
}

const sourceIndexes = new WeakMap<RSeq, ReturnType<typeof index>>();

export function retimeCaptionCuts<S extends RSeq>(before: S, after: S): S {
  if (before === after) return after;
  const prior = sourceIndexes.get(before) ?? index(before);
  sourceIndexes.set(before, prior);
  const next = index(after);
  let changed = false;
  const tracks = (after.tracks || []).map(track => {
    if (track.type !== 'caption') return track;
    let changedTrack = false;
    const clips = (track.clips || []).map(c => {
      const ws = c.words as Word[] | undefined;
      if ((c.style as { animation?: string } | undefined)?.animation !== 'typewriter' || !ws?.length) return c;
      const prev = prior.clips.get(c.id) || prior.byWords.get(c.words) || prior.clips.get(c.id.split('__')[0]);
      const prevWords = prev?.words as Word[] | undefined;
      if (!prev || !prevWords || prevWords.length !== ws.length || spells(prevWords) !== spells(ws)) return c;
      const head = c.timeline_start - prev.timeline_start;
      const tail = c.timeline_end - prev.timeline_end;
      const copied = c.id !== prev.id && c.id.includes('__c_');
      const moved = copied || (Math.abs(head) > .0005 && Math.abs(head - tail) < .011);
      const first = prevWords[0];
      const legacyShift = !first.timelineTimed && (first.start < prev.timeline_start - .05 || first.start >= prev.timeline_end)
        ? prev.timeline_start - first.start : 0;
      let speechMoved = false;
      const projected = prevWords.map((w, i) => {
        const at = w.start + legacyShift;
        const cue = w.sourceCue || anchor(at, prior, prev.link_id);
        let start = ws[i].start !== w.start ? ws[i].start + legacyShift : at + (moved ? head : 0);
        let sourceCue = cue;
        if (cue) {
          const host = project(cue, next, start, copied);
          if (host) {
            const inSource = timelineTime(host, cue.time);
            // A head trim can leave the phrase already in progress at the join.
            // If its onset was cut off the tail, do not reveal it over the next take.
            const speech = inSource >= host.timeline_end - .0005
              ? Math.max(c.timeline_end, host.timeline_end)
              : Math.max(host.timeline_start, inSource);
            if (Math.abs(speech - at) > .0005) speechMoved = true;
            // Moving just the caption is an intentional new placement.
            if (moved && Math.abs(speech - at) < .001 && Math.abs(head) > .001) {
              sourceCue = anchor(start, next, c.link_id);
            } else {
              start = speech;
              sourceCue = { ...cue, clip: host.id };
            }
          } else {
            sourceCue = undefined;
          }
        }
        return { ...w, start: round(start), sourceCue, timelineTimed: true };
      });
      const words = projected.map((w, i) => ({ ...w, end: projected[i + 1]?.start ?? c.timeline_end }));
      const edgeChanged = Math.abs(head) + Math.abs(tail) > .0005 || c.id !== prev.id;
      if (!edgeChanged && !speechMoved) return c;
      if (!edgeChanged && words.every((w, i) => Math.abs(w.start - ws[i].start) < .0005)) return c;
      changedTrack = changed = true;
      return { ...c, words };
    });
    return changedTrack ? { ...track, clips } : track;
  });
  return changed ? { ...after, tracks } : after;
}
