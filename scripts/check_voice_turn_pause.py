"""Check a premature draft edit and a corrected instruction, with local speech transports only."""
import argparse
import array
import base64
import json
import math
import re
import sys
import subprocess
import tempfile
from pathlib import Path

from playwright.sync_api import expect, sync_playwright

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from app.services.voice_endpoint import finished_probability
from voice_goal_call import INIT

# The response is deliberately early, just as when the model guessed the end of a sentence.
# Reuse the product's real mic graph, tool dispatch, draft and playback worklet.
PEER = """
// Measure the signal going to the speaker, even though Chromium itself is muted.
window.levels = [];
const connectNode = AudioNode.prototype.connect;
AudioNode.prototype.connect = function(dest, ...args) {
  if (dest === this.context.destination) {
    const probe = this.context.createAnalyser();
    probe.fftSize = 256;
    connectNode.call(this, probe);
    const data = new Float32Array(probe.fftSize);
    setInterval(() => {
      probe.getFloatTimeDomainData(data);
      if (data.some(x => Math.abs(x) > .01)) window.levels.push(performance.now());
    }, 10);
  }
  return connectNode.call(this,dest,...args);
};
window.RTCPeerConnection = class {
  iceGatheringState = 'complete';
  addTrack() {}
  createDataChannel() {
    const channel = {readyState:'open', send(){}, close(){}};
    window.sendCall = (id, before, replacement) => channel.onmessage({data:JSON.stringify({
      type:'response.event', delegation_id:id, event:{type:'response.completed', response:{output:[
        {type:'function_call',name:'replace_text',call_id:id,arguments:JSON.stringify({
          before, after: replacement})}]}}})});
    this.channel=channel; return channel;
  }
  async createOffer(){ return {type:'offer',sdp:'local'}; }
  async setLocalDescription(offer){ this.localDescription=offer; }
  async setRemoteDescription(){
    const ctx = new AudioContext({sampleRate:48000}), dest = ctx.createMediaStreamDestination();
    const silent = ctx.createConstantSource(); silent.offset.value=0; silent.connect(dest); silent.start();
    await ctx.resume();
    this.ontrack({track: dest.stream.getAudioTracks()[0]});
    window.remoteVoice=()=>{
      const tone=ctx.createOscillator(), gain=ctx.createGain(); gain.gain.value=.15;
      tone.connect(gain).connect(dest); tone.start(); tone.stop(ctx.currentTime+.25);
    };
    this.channel.onmessage({data:'{"type":"session.started"}'});
  }
  close(){}
};
"""

def pulse(page, frequency):
    pcm = array.array('h', (round(6000 * math.sin(2*math.pi*frequency*i/16000)) for i in range(8000)))
    page.evaluate('data => window.__say(data, 16000)', base64.b64encode(pcm.tobytes()).decode())


def say_fragment(page, words):
    with tempfile.TemporaryDirectory() as directory:
        audio = Path(directory) / 'speech.aiff'
        subprocess.run(['say', '-v', 'Kyoko', '-o', str(audio), words], check=True)
        pcm = subprocess.check_output(['ffmpeg','-loglevel','error','-i',str(audio),'-ar','16000',
                                      '-ac','1','-f','s16le','-'])
    samples = array.array('h', pcm)
    last = next(i for i in range(len(samples)-1,-1,-1) if abs(samples[i]) > 300)
    page.evaluate('data => window.__say(data, 16000)', base64.b64encode(samples[:last+1].tobytes()).decode())


def check(base, japanese):
    # Prewarm outside the realtime path. The product itself also tolerates a cold classifier.
    finished_probability(bytes(16000))
    with sync_playwright() as p:
        browser = p.chromium.launch(args=['--mute-audio', '--autoplay-policy=no-user-gesture-required'])
        for provider, title in [('live','Live 1.1'), ('gemini','Gemini 4 Live')]:
            page = browser.new_page(viewport={'width':390, 'height':844}, service_workers='block')
            page.add_init_script(INIT + PEER)
            page.route('**/api/v1/voicelog/draft-voice/session', lambda route:
                route.fulfill(json={'model':'gemini-4-live','sdp':'local','token':'auth_tokens/local'}))
            page.route('**/api/v1/voicelog/speech/endpoint', lambda route:
                route.fulfill(json={'probability':finished_probability(route.request.post_data_buffer)}))
            gemini_ws = []
            turns = []
            def socket(ws):
                gemini_ws.append(ws)
                def message(data):
                    event = json.loads(data)
                    if 'setup' in event:
                        ws.send(json.dumps({'setupComplete':{}}))
                    realtime = event.get('realtimeInput',{})
                    for key in ('activityStart','activityEnd'):
                        if key in realtime: turns.append(key)
                ws.on_message(message)
            page.route_web_socket(re.compile(r'^wss://[^/]*googleapis\.com/'), socket)
            page.goto(base+'/voice-draft')
            section = page.locator('section').filter(has=page.get_by_role('heading', name=title, exact=True))
            field = section.get_by_role('textbox')
            original = field.input_value()
            section.get_by_role('button',name=title+' で話す').click()
            expect(section.get_by_role('status')).to_have_text('話してください',timeout=15000)
            before = 'ご都合をお聞かせください。' if japanese else '木曜日の午後'
            final = '金曜日にご返信ください。' if japanese else '金曜日の夕方'
            def offer_edit(key, new):
                if provider == 'live':
                    page.evaluate('([key,before,value]) => {void window.sendCall(key,before,value)}', [key,before,new])
                else:
                    gemini_ws[0].send(json.dumps({'toolCall':{'functionCalls':[{
                        'id': key,'name':'replace_text','args':{'before':before,'after':new}}]}}))
            def remote_voice():
                if provider == 'live':
                    page.evaluate('window.remoteVoice()')
                else:
                    pcm = array.array('h', (round(6000*math.sin(i/12)) for i in range(6000)))
                    gemini_ws[0].send(json.dumps({'serverContent':{'modelTurn':{'parts':[{
                        'inlineData':{'mimeType':'audio/pcm;rate=24000',
                                      'data':base64.b64encode(pcm.tobytes()).decode()}}]}}}))
            if japanese: say_fragment(page, '最後の一文を、明日に、えっと')
            else: pulse(page,240)
            page.wait_for_timeout(350)
            remote_voice()
            offer_edit('premature','金曜日の午前')
            page.wait_for_timeout(150)
            assert field.input_value() == original, f'{title}: 話の途中で本文が変更された'
            assert not page.evaluate('window.levels.length'), f'{title}: 話の途中に音声が出た'
            if japanese: say_fragment(page, '金曜日にご返信ください、に直して')
            else: pulse(page,360)
            if provider == 'gemini':
                assert turns == ['activityStart'], turns
            page.wait_for_timeout(2950)
            assert field.input_value() == original, f'{title}: 続きで取り消した変更が反映された'
            if provider == 'gemini':
                assert turns == ['activityStart','activityEnd'],turns
            assert not page.evaluate('window.levels.length'), f'{title}: 言い直す前の返事が流れた'
            remote_voice()
            page.wait_for_function('window.levels.length > 0', timeout=2500)
            offer_edit('final',final)
            expect(field).to_have_value(original.replace(before,final))
            section.get_by_role('button',name='音声を終了',exact=True).click()
            print(title,'途中の編集なし／続きは同じ発話／最終指示を1回反映',flush=True)
            page.close()
        browser.close()

if __name__ == '__main__':
    parser=argparse.ArgumentParser()
    parser.add_argument('base')
    parser.add_argument('--japanese', action='store_true', help='試験用の日本語音声をファイルに生成して使う')
    args = parser.parse_args()
    check(args.base.rstrip('/'), args.japanese)
