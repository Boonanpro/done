import { voiceGain } from './call-tones';

// A linear boost up to 75% of full scale, then a smooth ceiling for loud peaks.
// No lookahead or automatic changes in level between words.
function replyCurve() {
  const gain = voiceGain();
  const curve = new Float32Array(4097);
  for (let i = 0; i < curve.length; i++) {
    const x = (i / 2048 - 1) * gain;
    const excess = Math.abs(x) - .75;
    curve[i] = excess <= 0 ? x : Math.sign(x) * (.75 + .24 * Math.tanh(excess / .24));
  }
  return curve;
}

// Keep the WebRTC element consuming the track in Chromium. Only one path plays:
// the boosted stream while Web Audio runs, native playback if it is unavailable.
export function attachReplyVolume(ctx: AudioContext, stream: MediaStream, element: HTMLAudioElement) {
  let source: MediaStreamAudioSourceNode | undefined;
  let volume: WaveShaperNode | undefined;
  const sync = () => {
    element.muted = ctx.state === 'running';
  };
  const detach = () => {
    ctx.removeEventListener('statechange', sync);
    source?.disconnect();
    volume?.disconnect();
    element.muted = false;
  };
  try {
    source = ctx.createMediaStreamSource(stream);
    volume = ctx.createWaveShaper();
    volume.curve = replyCurve();
    source.connect(volume).connect(ctx.destination);
    ctx.addEventListener('statechange', sync);
    sync();
    if (ctx.state === 'suspended') void ctx.resume().catch(() => {});
  } catch {
    detach();
  }
  return detach;
}
