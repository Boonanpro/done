import { createSpeechDetector } from './speech-detector';

// The mic delivers one 20 ms, 16 kHz packet at a time, including during pauses.
// Keep enough context for Smart Turn and invalidate an old decision when the owner continues.
export class SpeechTurn {
  held = false;
  revision = 0;
  private quiet = 0;
  private speaking = 0;
  private history: Int16Array[] = [];
  private pending: AbortController | null = null;
  private releaseAt = 0;
  private waiters: Array<(valid: boolean) => void> = [];
  private closed = false;

  static async open(classify: typeof classifySpeech, change: SpeechTurn['change']) {
    return new SpeechTurn(await createSpeechDetector(), classify, change);
  }

  private constructor(
    private detector: Awaited<ReturnType<typeof createSpeechDetector>>,
    private classify: (clip: Int16Array, signal: AbortSignal) => Promise<number>,
    private change: (state: 'start' | 'resume' | 'pause' | 'release') => void
  ) {}

  private settle(valid: boolean) {
    this.pending?.abort();
    this.pending = null;
    this.waiters.splice(0).forEach(resolve => resolve(valid));
  }

  whenFinished(waitForPause = false) {
    if (this.closed || !this.held) return Promise.resolve(!this.closed);
    if (!waitForPause && (this.speaking || this.quiet < 4)) return Promise.resolve(false);
    return new Promise<boolean>(resolve => this.waiters.push(resolve));
  }

  push(packet: Int16Array) {
    if (this.closed) return;
    this.history.push(packet);
    if (this.history.length > 400) this.history.shift();
    if (this.detector.detects(packet)) {
      this.speaking++;
      // WebRTC VAD briefly stays active after an isolated click. Require 120 ms
      // of classified speech before taking the speaker away from a reply.
      if (this.speaking === 6) {
        if (!this.held || this.quiet >= 4) {
          const resumed = this.held;
          this.held = true;
          this.revision++;
          this.settle(false);
          this.change(resumed ? 'resume' : 'start');
        }
        this.quiet = 0;
        this.releaseAt = 130;
      }
      return;
    }
    this.speaking = 0;
    if (!this.held) {
      if (this.history.length > 12) this.history.splice(0, this.history.length - 12);
      return;
    }
    this.quiet++;
    if (this.quiet === 4) this.change('pause');
    if (this.quiet === 15) {
      const request = new AbortController();
      this.pending?.abort();
      this.pending = request;
      const clip = new Int16Array(this.history.length * packet.length);
      this.history.forEach((p, i) => clip.set(p, i * packet.length));
      void this.classify(clip, request.signal).then(probability => {
        if (!request.signal.aborted && probability >= .92) this.releaseAt = 65;
      }).catch(() => { /* An unavailable classifier keeps the longer pause. */ });
    }
    if (this.quiet >= this.releaseAt) {
      this.held = false;
      this.quiet = 0;
      this.history = [];
      this.change('release');
      this.settle(true);
    }
  }

  close() {
    if (this.closed) return;
    this.closed = true;
    this.detector.close();
    this.settle(false);
    this.history = [];
  }
}

export async function classifySpeech(clip: Int16Array, signal: AbortSignal) {
  const token = localStorage.getItem('done-token');
  const response = await fetch('/api/v1/voicelog/speech/endpoint', {
    method: 'POST', signal, cache: 'no-store',
    headers: { 'Content-Type': 'application/octet-stream', ...(token ? { Authorization: 'Bearer ' + token } : {}) },
    body: new Blob([new Uint8Array(clip.buffer as ArrayBuffer)]),
  });
  if (!response.ok) throw new Error('音声判定を取得できませんでした');
  return Number((await response.json()).probability);
}

export async function observeMicrophone(ctx: AudioContext, stream: MediaStream, onPCM: (pcm: Int16Array) => void) {
  await ctx.audioWorklet.addModule('/gemini-mic-worklet.js');
  const mic = ctx.createMediaStreamSource(stream);
  const filter = ctx.createBiquadFilter();
  filter.type = 'lowpass';
  filter.frequency.value = 7600;
  const node = new AudioWorkletNode(ctx, 'gemini-mic');
  node.port.onmessage = ({ data }: MessageEvent<ArrayBuffer>) => onPCM(new Int16Array(data));
  mic.connect(filter).connect(node).connect(ctx.destination);
  return () => { node.port.close(); mic.disconnect(); filter.disconnect(); node.disconnect(); };
}
