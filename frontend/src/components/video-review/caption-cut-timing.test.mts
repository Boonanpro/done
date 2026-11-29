import assert from 'node:assert/strict';
import { retimeCaptionCuts } from './caption-cut-timing.ts';
import { revealTokens } from './caption-reveal.ts';
import type { RevealWord } from './caption-reveal.ts';
import { applySlip, applyRoll, applySlide, splitAt, overwriteMoved } from './timeline-ops.ts';
import { rippleTrim, rippleDeleteMain, closeMainGaps } from './ripple-edit.ts';
import type { RSeq, RLane } from './ripple-edit.ts';

const voice = (id: string, start: number, end: number, source: number) => ({
  id, timeline_start: start, timeline_end: end, asset_id: 'mic', role: 'voice',
  source_start: source, source_end: source + end - start,
});
const seq: RSeq = { tracks: [
  { type: 'audio', clips: [voice('left', 0, 2, 10), voice('right', 2, 7, 40)] },
  { type: 'caption', clips: [{ id: 'cap', text: '前半後半', timeline_start: 1, timeline_end: 6,
    style: { animation: 'typewriter' }, words: [{ text: '前半', start: 1, end: 4 }, { text: '後半', start: 4, end: 6 }] }] },
] };
const lanes = new Map<string, RLane>([['left', { zone: 'visual', layer: 0 }], ['right', { zone: 'visual', layer: 0 }], ['cap', { zone: 'visual', layer: 2 }]]);
function starts(s: RSeq, id = 'cap') {
  const c = s.tracks!.flatMap(t => t.clips || []).find(c => c.id === id)!;
  return revealTokens({ text: String(c.text), start: c.timeline_start, end: c.timeline_end, words: c.words as RevealWord[] }, 'typewriter').map(w => w.start);
}
// The two phrases belong to different source clips. A cut between them has no effect on the first phrase.
const edited = (s: RSeq) => retimeCaptionCuts(seq, s);
assert.deepEqual(starts(edited(rippleTrim(seq, [], ['right'], 'start', .7, lanes, 0).seq)), [1, 3.3]);
assert.deepEqual(starts(edited(rippleTrim(seq, [], ['left'], 'end', -.4, lanes, 0).seq)), [1, 3.6]);
const grown = edited(rippleTrim(seq, [], ['left'], 'end', 3, lanes, 0).seq);
assert.deepEqual(starts(grown), [1, 7]);
assert.equal(grown.tracks![1].clips![0].timeline_end, 9);
const slip = edited(applySlip(seq, ['right'], .4, () => 100).seq);
assert.deepEqual(starts(slip), [1, 4.4]);
const reloaded = JSON.parse(JSON.stringify(slip));
assert.deepEqual(starts(retimeCaptionCuts(reloaded, applySlip(reloaded, ['right'], -.2, () => 100).seq)), [1, 4.2]);
assert.deepEqual(starts(edited(applyRoll(seq, ['left'], ['right'], .35, () => 100).seq)), [1, 4]);
assert.deepEqual(starts(edited(applySlide(seq, ['right'], ['left'], [], .5, () => 100, { minStart: 0, maxEnd: Infinity }).seq)), [1, 4.5]);
// Trimming or splitting a caption never restarts its reveal.
assert.deepEqual(starts(edited(overwriteMoved(seq, new Map([['cap', { timeline_start: 2 }]]), lanes))), [1, 4]);
const split = edited(splitAt(seq, 3, () => true, () => 'new'));
assert.deepEqual(starts(split, 'cap__s_new'), [1, 4]);
const cut = retimeCaptionCuts(split, rippleDeleteMain(split, [], ['left']).seq);
assert.equal(starts(cut, 'cap__s_new')[1], 2);
// Closing a gap or moving a caption by less than its duration must move the second reveal exactly once.
const gap: RSeq = structuredClone(seq);
gap.tracks![0].clips![0].timeline_end = 1.5;
assert.deepEqual(starts(retimeCaptionCuts(gap, closeMainGaps(gap, [], lanes, 0).seq)), [1, 3.5]);
assert.deepEqual(starts(edited(overwriteMoved(seq, new Map([['cap', { timeline_start: 1.3, timeline_end: 6.3 }]]), lanes))), [1.3, 4.3]);
console.log('caption cuts follow the source audio');
