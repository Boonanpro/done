import test from 'node:test';
import assert from 'node:assert/strict';
import { runInNewContext } from 'node:vm';
import { readFileSync } from 'node:fs';

const processors = new Map();
runInNewContext(readFileSync(new URL('../../../public/draft-audio.js', import.meta.url), 'utf8'), {
  sampleRate: 48000,
  AudioWorkletProcessor: class { port = {postMessage() {}}; },
  registerProcessor: (name, cls) => processors.set(name, cls),
});

function micScenario(input) {
  const mic = new (processors.get('draft-microphone'))();
  const speaker = i => .2 * Math.sin(2*Math.PI*(175*i/48000 + 5*Math.sin(i/4800)));
  let peak = 0;
  for (let frame = 0; frame < 375; frame++) {
    const ref = Float32Array.from({length:128}, (_, j) => speaker(frame*128+j));
    const raw = Float32Array.from(ref, (_, j) => input(frame*128+j, speaker));
    const packet = new Float32Array(128);
    mic.process([[raw], [ref]], [[packet]]);
    for (const value of packet) peak = Math.max(peak, Math.abs(value));
  }
  return peak;
}

test('speaker echo and short noise are quiet upstream, sustained independent speech passes', () => {
  assert.equal(micScenario((i,speaker) => i>4800 ? speaker(i-4800)*.35 : 0), 0);
  assert.equal(micScenario(i => i>16000 && i<20800 ? .1*Math.sin(i*.35) : 0), 0);
  assert.ok(micScenario(i => i>16000 && i<34000 ? .18*Math.sin(i*.088) : 0) > .12);
});

test('an unconfirmed interruption preserves the exact remaining samples', () => {
  const reply = new (processors.get('draft-reply'))();
  const play = n => {
    const output = new Float32Array(128);
    reply.process([[new Float32Array(128).fill(n)]], [[output]]);
    return output[100];
  };
  const send = data => reply.port.onmessage({data});
  assert.equal(play(.5), .5);
  send('start');
  assert.equal(play(.25), 0);
  assert.equal(play(.125), 0);
  send('release');
  assert.equal(play(0), .25);
  assert.equal(play(0), .125);
  send('start');
  play(.25);
  send('confirmed');
  send('release');
  assert.equal(play(0), 0);
});
