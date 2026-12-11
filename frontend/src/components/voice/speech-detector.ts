// libfvad (WebRTC's speech/noise Gaussian mixture model), shipped with the page so that
// the microphone never has to send samples to another service for interruption detection.
interface Fvad {
  HEAP16: Int16Array;
  _malloc(bytes: number): number;
  _free(ptr: number): void;
  _fvad_new(): number;
  _fvad_set_sample_rate(handle: number, rate: number): number;
  _fvad_set_mode(handle: number, mode: number): number;
  _fvad_process(handle: number, buf: number, samples: number): number;
  _fvad_free(handle: number): void;
}

export async function createSpeechDetector() {
  // The upstream ES module locates fvad.wasm relative to its own URL.
  const url = '/libfvad/fvad.js';
  const factory = await import(/* webpackIgnore: true */ /* turbopackIgnore: true */ url);
  const wasm: Fvad = await factory.default();
  const handle = wasm._fvad_new();
  const ptr = wasm._malloc(320 * 2);
  if (!handle || !ptr || wasm._fvad_set_sample_rate(handle, 16000) || wasm._fvad_set_mode(handle, 2)) {
    if (ptr) wasm._free(ptr);
    if (handle) wasm._fvad_free(handle);
    throw new Error('マイクの音声判定を準備できませんでした');
  }
  // Match the VAD input level across microphone gains. Estimate the background from
  // the quietest tenth of recent non-silent frames. This only scales the detector input.
  const powers: number[] = [];
  let scale = 1;
  let frames = 0;
  return {
    detects(packet: Int16Array) {
      if (packet.length !== 320) return false;
      let power = 0;
      for (const sample of packet) power += sample * sample;
      if (power > 0) {
        powers.push(power / packet.length);
        if (powers.length > 100) powers.shift();
        if (frames++ % 5 === 0) {
          const sorted = powers.slice().sort((a, b) => a - b);
          const floor = Math.sqrt(sorted[Math.floor(sorted.length / 10)]);
          scale = Math.max(.15, Math.min(1, 128 / floor));
        }
      }
      const frame = wasm.HEAP16.subarray(ptr / 2, ptr / 2 + packet.length);
      for (let i = 0; i < packet.length; i++) frame[i] = packet[i] * scale;
      return wasm._fvad_process(handle, ptr, packet.length) === 1;
    },
    close() { wasm._free(ptr); wasm._fvad_free(handle); },
  };
}
