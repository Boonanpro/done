import type { DraftVoice } from './draft-voice-tools';
import { SpeechTurn, classifySpeech, observeMicrophone } from './speech-turn';
import { PCMPlayer } from '@/lib/audio-playback';

type Tool = (name: string, args: Record<string, unknown>) => Record<string, unknown>;
type Hooks = { signal: AbortSignal; tool: Tool; ready: () => void; failed: (message: string) => void };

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
  if (provider === 'live') {
    await ctx.audioWorklet.addModule('/voice-turn-playout.js');
    signal.throwIfAborted();
    const playout = new AudioWorkletNode(ctx, 'voice-turn-playout');
    playout.connect(ctx.destination);
    const turn = new SpeechTurn(classifySpeech, state => playout.port.postMessage(state));
    cleanup(() => { turn.close(); playout.port.close(); playout.disconnect(); });
    cleanup(await observeMicrophone(ctx, stream, packet => turn.push(packet)));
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
    for (const track of stream.getAudioTracks()) peer.addTrack(track, stream);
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
    channel.onmessage = async ({ data }) => {
      if (signal.aborted) return;
      const message = JSON.parse(data);
      if (message.type === 'session.started') hooks.ready();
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
      if (calls.length) channel.send(JSON.stringify({ type: 'response.create', event_id: crypto.randomUUID() }));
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

  const player = new PCMPlayer();
  player.init();
  cleanup(() => player.destroy());
  const [{ GoogleGenAI }, info] = await Promise.all([
    import('@google/genai'), credentials(provider, signal),
  ]);
  signal.throwIfAborted();
  const client = new GoogleGenAI({ apiKey: info.token, httpOptions: { apiVersion: 'v1alpha' } });
  let listen = false;
  const turn = new SpeechTurn(classifySpeech, state => {
    if (!listen || signal.aborted) return;
    if (state === 'start') {
      if (player.playing) player.stop();
      session.sendRealtimeInput({ activityStart: {} });
      for (const packet of preroll) sendPCM(packet);
    } else if (state === 'release') {
      session.sendRealtimeInput({ activityEnd: {} });
    }
  });
  const preroll: Int16Array[] = [];
  cleanup(() => turn.close());
  const session = await client.live.connect({
    model: info.model,
    config: { realtimeInputConfig: { automaticActivityDetection: { disabled: true } } },
    callbacks: {
      onmessage: message => {
        if (signal.aborted) return;
        if (message.setupComplete) { listen = true; hooks.ready(); }
        const content = message.serverContent;
        if (content?.interrupted) player.stop();
        for (const part of content?.modelTurn?.parts || []) {
          if (!turn.held && part.inlineData?.mimeType?.startsWith('audio/pcm') && part.inlineData.data) {
            player.play(Uint8Array.from(atob(part.inlineData.data), c => c.charCodeAt(0)).buffer);
          }
        }
        const calls = message.toolCall?.functionCalls || [];
        if (calls.length) session.sendToolResponse({ functionResponses: calls.map(call => ({
          id: call.id, name: call.name, response: turn.held
            ? { error: '本人が話を続けています' } : hooks.tool(call.name || '', call.args || {}),
        })) });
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
  cleanup(await observeMicrophone(ctx, stream, packet => {
    if (!listen || signal.aborted) return;
    turn.push(packet);
    if (turn.held) sendPCM(packet);
    preroll.push(packet);
    if (preroll.length > 10) preroll.shift();
  }));
}
