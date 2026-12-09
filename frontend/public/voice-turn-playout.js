// Retain the start of a reply that arrives while the owner finishes a sentence.
class TurnPlayout extends AudioWorkletProcessor {
  constructor() {
    super();
    this.samples = new Float32Array(Math.ceil(sampleRate * 3));
    this.read = this.write = this.count = 0;
    this.held = this.capturing = this.listenForReply = false;
    this.recentSpeech = 0;
    this.port.onmessage = ({ data }) => {
      if (data === 'pause') { this.listenForReply = true; return; }
      this.held = data !== 'release';
      if (this.held) {
        this.listenForReply = false;
        this.read = this.write = this.count = 0;
        this.capturing = false;
      }
    };
  }
  process(inputs, outputs) {
    const input = inputs[0]?.[0], out = outputs[0]?.[0];
    if (!out) return true;
    for (let i = 0; i < out.length; i++) {
      const sample = input?.[i] || 0;
      if (this.held) {
        if (this.listenForReply && !this.recentSpeech && Math.abs(sample) > .001) this.capturing = true;
        if (this.capturing && this.count < this.samples.length) this.enqueue(sample);
        out[i] = 0;
      } else if (this.count) {
        out[i] = this.samples[this.read];
        this.read = (this.read + 1) % this.samples.length;
        this.count--;
        // Drop trailing digital silence to catch up to real time between replies.
        if (Math.abs(sample) > .0001 || Math.abs(out[i]) > .0001) this.enqueue(sample);
      } else {
        out[i] = sample;
      }
      this.recentSpeech = Math.abs(sample) > .001 ? Math.round(sampleRate * .08) : Math.max(0, this.recentSpeech - 1);
    }
    return true;
  }
  enqueue(sample) {
    this.samples[this.write] = sample;
    this.write = (this.write + 1) % this.samples.length;
    this.count++;
  }
}
registerProcessor('voice-turn-playout', TurnPlayout);
