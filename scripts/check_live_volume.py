"""Measure browser call playout locally. No real microphone, speaker, API or call."""
import sys
from urllib.parse import urlsplit
from playwright.sync_api import sync_playwright

SETUP = """
localStorage.setItem('done-token','offline');
const connect = AudioNode.prototype.connect;
const meters = new Map();
AudioNode.prototype.connect = function(dest,...args) {
  if (dest === this.context.destination) {
    if (!meters.has(this.context)) meters.set(this.context,this.context.createAnalyser());
    return connect.call(this,meters.get(this.context),...args);
  }
  return connect.call(this,dest,...args);
};
const ctx = new AudioContext({sampleRate:48000});
const mic = ctx.createMediaStreamDestination().stream;
navigator.mediaDevices.getUserMedia = async () => mic.clone();
const remote = ctx.createMediaStreamDestination();
const tone = ctx.createOscillator(), level = ctx.createGain();
tone.frequency.value = 375;
tone.connect(level).connect(remote);
level.gain.value = .1;
tone.start();
const ref = ctx.createAnalyser();
level.connect(ref);
window.RTCPeerConnection = class {
  iceGatheringState = 'complete';
  addTrack(track) {window.uplink = track;}
  createDataChannel() {return this.dc = Object.assign(new EventTarget(), {close(){}});}
  async createOffer() {return {};}
  async setLocalDescription() {}
  async setRemoteDescription() {
    await ctx.resume();
    this.ontrack({streams:[remote.stream],track:remote.stream.getAudioTracks()[0]});
    this.dc.onmessage({data:JSON.stringify({type:'session.started'})});
  }
  close() {}
};
window.setRunning = async running => {
  const call = [...meters.keys()].find(c => c.state !== 'closed');
  if (running) await call.resume();
  else await call.suspend();
};
const peak = meter => {
  const samples = new Float32Array(meter.fftSize);
  meter.getFloatTimeDomainData(samples);
  return Math.max(...samples.map(Math.abs));
};
window.measure = async amplitude => {
  level.gain.value = amplitude;
  await new Promise(r => setTimeout(r,350));
  const element = document.querySelector('audio');
  const input = peak(ref);
  const native = element.muted || element.paused ? 0 : input * element.volume;
  const graph = [...meters.values()].filter(m=>m.context.state==='running')
                  .reduce((s,m)=>s+peak(m),0);
  return {input, native, graph, total: native + graph, mic: uplink.readyState};
};
"""

def check(port):
    with sync_playwright() as p:
        browser = p.chromium.launch(args=['--mute-audio'])
        assert '--mute-audio' in browser.new_browser_cdp_session().send('Browser.getBrowserCommandLine')['arguments']
        page = browser.new_page(service_workers='block')
        base = f'http://127.0.0.1:{port}'
        def offline(route):
            path = urlsplit(route.request.url).path
            if not route.request.url.startswith(base + '/'):
                return route.abort()
            if path == '/call' or path.startswith('/_next/'):
                return route.continue_()
            if path.endswith('/projects'):
                return route.fulfill(json={'projects':[{'room_id':'local','metadata':{'role':'command_center'}}]})
            if path.endswith('/live/session'):
                return route.fulfill(json={'session':{'id':'offline'},'transport':{'sdp':''}})
            route.fulfill(json={'jobs':[], 'accepted':True})
        page.route('**/*', offline)
        page.add_init_script(SETUP)
        page.on('pageerror',lambda e: print(str(e)[:200]))
        page.goto(base + '/call')
        page.get_by_role('button',name='ダンに電話する').click(timeout=10000)
        page.wait_for_function("document.querySelector('audio')?.srcObject && !document.querySelector('audio').paused",timeout=5000)
        page.wait_for_timeout(600)
        rows = [page.evaluate('measure', a) for a in (.1,.3,.98)]
        print(rows, flush=True)
        page.evaluate('setRunning', False)
        fallback = page.evaluate('measure', .1)
        page.evaluate('setRunning', True)
        restored = page.evaluate('measure', .1)
        print('Suspended and resumed:', fallback, restored)
        page.get_by_role('button', name='通話を終了').click(timeout=5000)
        page.wait_for_function("!document.querySelector('audio')",timeout=5000)
        browser.close()
        for row, expected in zip(rows, (.1,.3,.98)):
            if abs(row['input']-expected) > .01: raise RuntimeError('Invalid test signal')
            assert row['mic'] == 'live'
        assert .09 < fallback['total'] < .11, 'Native playback should take over when suspended'
        for row in [*rows[:2], restored]:
            assert 1.38 < row['total']/row['input'] < 1.45, 'Expected +3 dB on ordinary speech levels'
        assert .9 < rows[2]['total'] < .999, 'Loud peaks must stay below full scale'

if __name__ == '__main__':
    check(int(sys.argv[1]))
