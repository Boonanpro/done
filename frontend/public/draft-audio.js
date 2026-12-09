// Both providers hear the same filtered microphone. Compare the returned speaker signal with
// the actual mic across acoustic delays, then require sustained voiced energy for a barge-in.
class DraftMic extends AudioWorkletProcessor {
  constructor() {
    super();
    this.block = Math.round(sampleRate * .02);
    this.delay = new Float32Array(this.block * 10);
    this.reference = new Float32Array(1200); // 300 ms at 4 kHz
    this.voice = new Float32Array(80);
    this.cursor = this.refAt = this.frame = this.energy = this.refEnergy = this.sub = 0;
    this.micSum = this.refSum = this.div = 0;
    this.tail = this.pass = 0;
    this.votes = [];
  }
  decide() {
    if (this.refEnergy / this.block > .000004) this.tail = 20;
    else this.tail = Math.max(0, this.tail - 1);
    const a = this.voice, n = a.length, ring = this.reference;
    let power = 0, crosses = 0;
    for (let i=0; i<n; i++) { power += a[i]*a[i]; if (i && a[i]*a[i-1]<0) crosses++; }
    let voiced = this.energy / this.block > .000075 && crosses >= 2 && crosses < 50;
    if (voiced && this.tail) {
      for (let lag=0; lag<=1024 && voiced; lag+=2) {
        let dot=0, refPower=0, at=(this.refAt+ring.length-n-lag)%ring.length;
        for (let i=0; i<n; i++) {
          const b=ring[at]; dot+=a[i]*b; refPower+=b*b; if (++at===ring.length) at=0;
        }
        if (refPower>.00001 && dot*dot>.34*power*refPower) voiced=false;
      }
    }
    this.votes.push(voiced ? 1 : 0);
    if (this.votes.length>9) this.votes.shift();
    if (this.votes.reduce((x,y)=>x+y,0)>=7) this.pass=14;
    else this.pass=Math.max(0,this.pass-1);
    this.frame=this.energy=this.refEnergy=this.sub=0;
  }
  process(inputs,outputs) {
    const mic=inputs[0]?.[0], ref=inputs[1]?.[0], out=outputs[0][0];
    for (let i=0;i<out.length;i++) {
      const x=mic?.[i]||0, y=ref?.[i]||0;
      out[i]=!this.tail || this.pass ? this.delay[this.cursor] : 0;
      this.delay[this.cursor]=x; this.cursor=(this.cursor+1)%this.delay.length;
      this.energy+=x*x; this.refEnergy+=y*y;
      this.micSum+=x; this.refSum+=y;
      if (++this.div===12) {
        this.voice[this.sub++]=this.micSum/12; this.reference[this.refAt]=this.refSum/12;
        this.refAt=(this.refAt+1)%this.reference.length; this.micSum=this.refSum=this.div=0;
      }
      if (++this.frame===this.block) this.decide();
    }
    return true;
  }
}

// Pause at the current sample. A tentative interruption never erases a queued reply.
class DraftReply extends AudioWorkletProcessor {
  constructor() {
    super();
    this.held = false;
    this.buffer = [];
    this.head = 0;
    this.sounding = false;
    this.tail = 0;
    this.wasSpeaking = false;
    this.port.onmessage = ({data}) => {
      if (data === 'start' || data === 'resume') {
        if (!this.held) this.wasSpeaking = this.sounding || this.head < this.buffer.length;
        this.held = true;
      }
      if (data === 'confirmed' && this.held && this.wasSpeaking) {
        this.buffer = [];
        this.head = 0;
        this.wasSpeaking = false;
      }
      if (data === 'release') this.held = false;
    };
  }
  process(inputs, outputs) {
    const input = inputs[0]?.[0];
    const output = outputs[0][0];
    const queued = this.head < this.buffer.length;
    if (this.held || queued) {
      if (input && (input.some(x => Math.abs(x) > .00005) || (queued && this.held))) {
        this.buffer.push(input.slice());
      }
      if (!this.held && queued) output.set(this.buffer[this.head++]);
      if (this.head >= 256 || this.head === this.buffer.length) {
        this.buffer = this.buffer.slice(this.head);
        this.head = 0;
      }
    } else if (input) {
      output.set(input);
    }
    if (output.some(x => Math.abs(x) > .0008)) this.tail = Math.ceil(sampleRate * .5 / output.length);
    else this.tail = Math.max(0, this.tail - 1);
    const sounding = this.tail > 0;
    if (sounding !== this.sounding) {
      this.sounding = sounding;
      this.port.postMessage(sounding);
    }
    return true;
  }
}
registerProcessor('draft-microphone',DraftMic);
registerProcessor('draft-reply',DraftReply);
