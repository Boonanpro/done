import { voiceGain } from './call-tones';

export type PlaybackState = {
  event: string;
  context: AudioContextState;
  path: 'graph' | 'element';
  muted: boolean;
  paused: boolean;
  held: boolean;
  sounding: boolean;
};

// Chrome needs the element to consume the remote WebRTC track even when the graph plays it.
// Exactly one of the limiter and the element is allowed to feed the speakers.
export function attachCallPlayback(ctx: AudioContext, audio: HTMLAudioElement, track: RTCTrackEvent,
  playout: AudioWorkletNode, held: () => boolean, record: (state: PlaybackState) => void,
  blocked: (value: boolean) => void) {
  let native = false;
  let sounding = false;
  let closed = false;
  let limiter: DynamicsCompressorNode | undefined;
  let source: MediaStreamAudioSourceNode | undefined;
  let previousEnergy = 0;
  let missing = 0;
  let checking = false;
  let lastSnapshot = performance.now();
  const report = (event: string) => {
    if (!closed) record({ event, context: ctx.state, path: native ? 'element' : 'graph',
      muted: audio.muted, paused: audio.paused, held: held(), sounding });
  };
  const play = () => {
    void audio.play().then(() => {
      if (!closed) { blocked(false); report('playing'); }
    }).catch(() => {
      if (!closed) { blocked(true); report('blocked'); }
    });
  };
  const syncMute = () => { audio.muted = !native || held(); };
  const fallback = (why: string) => {
    if (closed) return;
    if (!native) {
      limiter?.disconnect();
      native = true;
      syncMute();
      play();
      report(why);
    } else syncMute();
  };
  const contextChanged = () => {
    if (ctx.state !== 'running') fallback('context');
    else syncMute();
    report('state');
  };
  const processorError = () => fallback('processor');
  const signal = ({ data }: MessageEvent) => {
    sounding = data === true;
    if (sounding) missing = 0;
    report('output');
  };
  const stream = track.streams[0] || new MediaStream([track.track]);
  audio.muted = true;
  audio.srcObject = stream;
  playout.port.onmessage = signal;
  playout.addEventListener('processorerror', processorError);
  ctx.addEventListener('statechange', contextChanged);
  try {
    source = ctx.createMediaStreamSource(stream);
    const gain = ctx.createGain();
    gain.gain.value = voiceGain();
    limiter = ctx.createDynamicsCompressor();
    limiter.threshold.value = -2; limiter.knee.value = 0; limiter.ratio.value = 20;
    limiter.attack.value = .002; limiter.release.value = .2;
    source.connect(playout); playout.connect(gain); gain.connect(limiter); limiter.connect(ctx.destination);
    if (ctx.state === 'running') play();
    else { void ctx.resume().catch(() => {}); fallback('context'); }
  } catch { fallback('graph-error'); }
  report('track');

  // RTP audio energy comes from the receiver, independently of the Web Audio rendering thread.
  // A quiet remote peer and a deliberate pause while the owner speaks are both normal.
  const timer = window.setInterval(async () => {
    if (closed) return;
    if (performance.now() - lastSnapshot >= 5000) { lastSnapshot = performance.now(); report('sample'); }
    if (native || checking || !track.receiver) return;
    checking = true;
    try {
      const stats = await track.receiver.getStats();
      if (closed) return;
      stats.forEach(row => {
        if (row.type !== 'inbound-rtp' || typeof row.totalAudioEnergy !== 'number') return;
        const delta = row.totalAudioEnergy - previousEnergy;
        previousEnergy = row.totalAudioEnergy;
        if (held() || sounding) missing = 0;
        else if (delta > .000001) missing++;
        if (missing >= 2) fallback('silent-graph');
      });
    } catch { /* State changes and processor errors still have independent fallbacks. */ }
    finally { checking = false; }
  }, 250);
  return {
    turn(state: string) { syncMute(); report(state); },
    retry() { if (ctx.state !== 'running') void ctx.resume().catch(() => {}); play(); },
    close() {
      if (closed) return;
      report('end');
      closed = true;
      clearInterval(timer);
      ctx.removeEventListener('statechange', contextChanged);
      playout.removeEventListener('processorerror', processorError);
      playout.port.onmessage = null;
      source?.disconnect(); limiter?.disconnect();
    },
  };
}
