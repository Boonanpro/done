import type { DraftVoice } from './draft-voice-tools';
import { SpeechTurn, classifySpeech, observeMicrophone } from './speech-turn';


type Tool = (name: string, args: Record<string, unknown>) => Record<string, unknown>;
type Hooks = { transcript: (role: string, words: string) => void; signal: AbortSignal; tool: Tool; ready: (notify: (message: string) => void) => void; failed: (message: string) => void };

// Hold a completion until the owner and the ongoing answer have finished.
function completeWhenQuiet(signal: AbortSignal, busy: () => boolean, deliver: () => void) {
  const check = () => {
    if (signal.aborted) return;
    if (busy()) setTimeout(check, 150);
    else deliver();
  };
  setTimeout(check, 450);
}

async function credentials(provider: DraftVoice, signal: AbortSignal, sdp?: string) {
  const token = localStorage.getItem('done-token');
  const response = await fetch('/api/v1/voicelog/draft-voice/session', {
    method: 'POST', signal, cache: 'no-store',
    headers: { 'Content-Type': 'application/json', ...(token ? { Authorization: 'Bearer ' + token } : {}) },
    body: JSON.stringify({ provider, sdp }),
  });
  if (response.status === 401 || response.status === 403) throw new Error('本人のアカウントでログインしてください');
  if (!response.ok) throw new Error('音声サービスに接続できませんでした');
  return response.json() as Promise<{ model: string; token: string; sdp: string }>;
}

export async function connectDraftVoice(provider: DraftVoice, hooks: Hooks) {
  const { signal } = hooks;
  const cleanup = (fn: () => void) => {
    if (signal.aborted) fn();
    else signal.addEventListener('abort', fn, { once: true });
  };
  const stream = await navigator.mediaDevices.getUserMedia({ audio: { echoCancellation: true, noiseSuppression: true } });
  cleanup(() => stream.getTracks().forEach(track => track.stop()));
  signal.throwIfAborted();
  const ctx = new AudioContext({ sampleRate: 48000 });
  cleanup(() => { void ctx.close(); });
  await ctx.resume();
  await ctx.audioWorklet.addModule('/draft-audio.js');
  signal.throwIfAborted();
  const playout = new AudioWorkletNode(ctx, 'draft-reply');
  const gate = new AudioWorkletNode(ctx, 'draft-microphone', { numberOfInputs: 2 });
  const uplink = ctx.createMediaStreamDestination();
  const mic = ctx.createMediaStreamSource(stream);
  mic.connect(gate);
  playout.connect(gate, 0, 1);
  gate.connect(uplink);
  playout.connect(ctx.destination);
  let audible = false;
  let quietSince = performance.now();
  playout.port.onmessage = ({ data }) => { audible = data === true; quietSince = performance.now(); };
  const playing = () => audible || performance.now() - quietSince < 350;
  cleanup(() => { playout.port.close(); playout.disconnect(); gate.disconnect(); mic.disconnect();
    uplink.stream.getTracks().forEach(track => track.stop()); });
  if (provider === 'live') {
    const turn = await SpeechTurn.open(classifySpeech, state => playout.port.postMessage(state));
    cleanup(() => { turn.close(); });
    cleanup(await observeMicrophone(ctx, uplink.stream, packet => turn.push(packet)));
    signal.throwIfAborted();
    const peer = new RTCPeerConnection();
    const audio = new Audio();
    const channel = peer.createDataChannel('oai-events');
    cleanup(() => {
      if (channel.readyState === 'open') channel.send(JSON.stringify({ type: 'session.close' }));
      peer.close();
      audio.pause();
      audio.srcObject = null;
    });
    for (const track of uplink.stream.getAudioTracks()) peer.addTrack(track, stream);
    peer.ontrack = event => {
      if (signal.aborted) return;
      const remote = new MediaStream([event.track]);
      audio.muted = true;
      audio.srcObject = remote;
      ctx.createMediaStreamSource(remote).connect(playout);
      void audio.play().catch(() => hooks.failed('音声を再生できません。もう一度開始してください'));
    };
    type Call = { type: string; name: string; call_id: string; arguments: string };
    const pending = new Map<string, Map<string, Call>>();
    const completed = new Set<string>();
    const revisions = new Map<string, number>();
    let speechAt = 0;
    let responsePending = false;
    const busy = () => turn.held || playing() || Date.now() - speechAt < 650;
    channel.onmessage = async ({ data }) => {
      if (signal.aborted) return;
      const message = JSON.parse(data);
      if (message.type === 'session.output_transcript.delta' || message.type === 'session.input_transcript.delta') {
        const role = message.type === 'session.input_transcript.delta' ? 'user' : 'assistant';
        hooks.transcript(role, message.delta || '');
        if (role === 'user' && message.delta?.trim()) playout.port.postMessage('confirmed');
        if (role === 'assistant') speechAt = Date.now();
      }
      if (message.type === 'session.started') hooks.ready(content => completeWhenQuiet(signal,
        () => busy() || responsePending, () => {
        if (channel.readyState === 'open') channel.send(JSON.stringify({ type: 'session.commentary.append',
          delegation_id: null, event_id: crypto.randomUUID(), content }));
      }));
      if (message.type === 'error' || message.type === 'session.closed') hooks.failed('Live の接続が終了しました');
      const event = message.event;
      if (message.type !== 'response.event' || !event) return;
      if (event.type === 'response.failed') { hooks.failed('Live が編集結果を返せませんでした'); return; }
      const key = message.delegation_id || event.response?.id || '';
      if (!revisions.has(key)) revisions.set(key, turn.revision);
      if (event.type === 'response.output_item.done' && event.item?.type === 'function_call') {
        const items = pending.get(key) || new Map<string, Call>();
        items.set(event.item.call_id, event.item);
        pending.set(key, items);
      }
      if (event.type !== 'response.completed') return;
      const items = pending.get(key) || new Map<string, Call>();
      pending.delete(key);
      for (const item of event.response?.output || []) {
        if (item.type === 'function_call') items.set(item.call_id, item);
      }
      const calls = [...items.values()].filter(item => !completed.has(item.call_id));
      const revision = revisions.get(key);
      revisions.delete(key);
      for (const item of calls) completed.add(item.call_id);
      const current = !calls.length || (await turn.whenFinished() && revision === turn.revision);
      if (signal.aborted || channel.readyState !== 'open') return;
      for (const item of calls) {
        let result;
        try { result = current ? hooks.tool(item.name, JSON.parse(item.arguments))
          : { error: '本人が話を続けています。最後まで聞いてください' }; }
        catch { result = { error: '変更内容を読めませんでした' }; }
        channel.send(JSON.stringify({ type: 'response.item.create', event_id: crypto.randomUUID(),
          item: { type: 'function_call_output', call_id: item.call_id, output: JSON.stringify(result) } }));
      }
      if (calls.length && !responsePending) {
        responsePending = true;
        completeWhenQuiet(signal, busy, () => {
          speechAt = Date.now() + 900;
          responsePending = false;
          if (channel.readyState === 'open') channel.send(JSON.stringify({ type: 'response.create', event_id: crypto.randomUUID() }));
        });
      }
    };
    channel.onclose = () => { if (!signal.aborted) hooks.failed('Live の接続が終了しました'); };
    await peer.setLocalDescription(await peer.createOffer());
    if (peer.iceGatheringState !== 'complete') {
      await new Promise<void>(resolve => {
        const done = () => { clearTimeout(timer); peer.removeEventListener('icegatheringstatechange', observe); resolve(); };
        const observe = () => { if (peer.iceGatheringState === 'complete') done(); };
        const timer = setTimeout(done, 3500);
        peer.addEventListener('icegatheringstatechange', observe);
        cleanup(done);
      });
    }
    const info = await credentials(provider, signal, peer.localDescription?.sdp);
    signal.throwIfAborted();
    await peer.setRemoteDescription({ type: 'answer', sdp: info.sdp });
    return;
  }

  let scheduledUntil = 0;
  const sources = new Set<AudioBufferSourceNode>();
  let interruptedSources: AudioBufferSourceNode[] = [];
  const [{ GoogleGenAI }, info] = await Promise.all([
    import('@google/genai'), credentials(provider, signal),
  ]);
  signal.throwIfAborted();
  const client = new GoogleGenAI({ apiKey: info.token, httpOptions: { apiVersion: 'v1alpha' } });
  let listen = false;
  const turn = await SpeechTurn.open(classifySpeech, state => {
    if (!listen || signal.aborted) return;
    playout.port.postMessage(state);
    if (state === 'start') {
      interruptedSources = [...sources];
      session.sendRealtimeInput({ activityStart: {} });
      for (const packet of preroll) sendPCM(packet);
    } else if (state === 'release') {
      session.sendRealtimeInput({ activityEnd: {} });
    }
  });
  let speaking = false;
  let lastAudio = 0;
  const answered = new Set<string>();
  const cancelled = new Set<string>();
  const preroll: Int16Array[] = [];
  cleanup(() => turn.close());
  const session = await client.live.connect({
    model: info.model,
    config: { realtimeInputConfig: { automaticActivityDetection: { disabled: true } } },
    callbacks: {
      onmessage: async message => {
        if (signal.aborted) return;
        if (message.setupComplete) {
          listen = true;
          hooks.ready(text => completeWhenQuiet(signal, () => turn.held || playing() || scheduledUntil > ctx.currentTime || (speaking && Date.now() - lastAudio < 3000),
            () => session.sendClientContent({ turns: [{ role: 'user', parts: [{ text }] }], turnComplete: true })));
        }
        const content = message.serverContent;
        if (content?.modelTurn) { speaking = true; lastAudio = Date.now(); }
        if (content?.turnComplete || content?.interrupted) speaking = false;
        if (content?.inputTranscription?.text?.trim() && turn.held) {
          playout.port.postMessage('confirmed');
          for (const source of interruptedSources) if (sources.has(source)) source.stop();
          if (interruptedSources.length) scheduledUntil = ctx.currentTime;
          interruptedSources = [];
        }
        hooks.transcript('user', content?.inputTranscription?.text || '');
        hooks.transcript('assistant', content?.outputTranscription?.text || '');
        for (const part of content?.modelTurn?.parts || []) {
          if (part.inlineData?.mimeType?.startsWith('audio/pcm') && part.inlineData.data) {
            const pcm = new Int16Array(Uint8Array.from(atob(part.inlineData.data), c => c.charCodeAt(0)).buffer);
            const buffer = ctx.createBuffer(1, pcm.length, 24000);
            const channel = buffer.getChannelData(0);
            for (let i = 0; i < pcm.length; i++) channel[i] = pcm[i] / 32768;
            const source = ctx.createBufferSource();
            source.buffer = buffer;
            source.connect(playout);
            scheduledUntil = Math.max(scheduledUntil, ctx.currentTime);
            source.start(scheduledUntil);
            scheduledUntil += buffer.duration;
            sources.add(source);
            source.onended = () => { sources.delete(source); source.disconnect(); };
          }
        }
        for (const id of message.toolCallCancellation?.ids || []) cancelled.add(id);
        const calls = (message.toolCall?.functionCalls || []).filter(call => !call.id || !answered.has(call.id));
        if (!calls.length) return;
        for (const call of calls) if (call.id) answered.add(call.id);
        const revision = turn.revision;
        const finished = await turn.whenFinished(true);
        if (signal.aborted) return;
        const responses = calls.filter(c => !c.id || !cancelled.has(c.id)).map(call => ({
          id: call.id, name: call.name, response: !finished || turn.revision !== revision
            ? { error: '本人が話を続けています' } : hooks.tool(call.name || '', call.args || {}),
        }));
        if (responses.length) session.sendToolResponse({ functionResponses: responses });
      },
      onerror: () => { if (!signal.aborted) hooks.failed('Gemini との通信に失敗しました'); },
      onclose: () => { if (!signal.aborted) hooks.failed('Gemini の接続が終了しました'); },
    },
  });
  cleanup(() => session.close());
  signal.throwIfAborted();
  function sendPCM(packet: Int16Array) {
    const bytes = new Uint8Array(packet.buffer, packet.byteOffset, packet.byteLength);
    session.sendRealtimeInput({ audio: { mimeType: 'audio/pcm;rate=16000',
      data: btoa(String.fromCharCode(...bytes)) } });
  }
  cleanup(await observeMicrophone(ctx, uplink.stream, packet => {
    if (!listen || signal.aborted) return;
    turn.push(packet);
    if (turn.held) sendPCM(packet);
    preroll.push(packet);
    if (preroll.length > 10) preroll.shift();
  }));
}
