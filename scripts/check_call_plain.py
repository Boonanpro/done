"""Open /call with a fake Live peer and a noisy fake mic (muted Chromium, no real call).

Passes when the page leaves turn-taking to Live: the mic track sent is the browser's own
echo-cancelled, noise-suppressed track, and Dan's reply keeps playing through fan noise
and the owner's speech (Live itself stops the reply when it hears the owner).
"""
import argparse
import base64
import subprocess
import tempfile
from pathlib import Path
from urllib.parse import urlsplit

from playwright.sync_api import sync_playwright
from voice_goal_call import INIT

PEER = r"""
localStorage.setItem('done-token', 'local-plain-test');
window.sentTracks = [];
const gum = navigator.mediaDevices.getUserMedia.bind(navigator.mediaDevices);
navigator.mediaDevices.getUserMedia = async c => { window.micConstraints = c; const s = await gum(c);
  window.micTrack = s.getAudioTracks()[0]; return s; };
window.RTCPeerConnection = class {
  iceGatheringState = 'complete';
  createDataChannel() { return this.channel = new EventTargetWithSend(); }
  addTrack(track) { window.sentTracks.push(track); return {replaceTrack: async () => {}}; }
  async createOffer(){return {type:'offer',sdp:'local'};}
  async setLocalDescription(offer){ this.localDescription=offer; }
  async setRemoteDescription(){
    const ctx=window.__mixCtx, dest=ctx.createMediaStreamDestination();
    const tone=ctx.createOscillator(); tone.frequency.value=730; tone.connect(dest); tone.start();
    window.remote=dest.stream;
    this.ontrack({track:dest.stream.getAudioTracks()[0],streams:[dest.stream]});
    this.channel.onmessage({data:'{"type":"session.started"}'});
  }
  close(){}
};
class EventTargetWithSend extends EventTarget { readyState='open'; send(){} close(){} }
window.startNoise=(level)=>{
  const ctx=window.__mixCtx, buf=ctx.createBuffer(1,48000,48000);
  let seed=1, slow=0; const ch=buf.getChannelData(0);
  for(let i=0;i<ch.length;i++){ seed=(Math.imul(seed,1664525)+1013904223)>>>0;
    const n=seed/2147483648-1; slow=.8*slow+.2*n; ch[i]=level*(n+1.375*slow); }
  const src=ctx.createBufferSource(); src.buffer=buf; src.loop=true; src.connect(window.__mixDest); src.start();
};
window.playingAll = () => { const a=document.querySelector('audio');
  return !!a && a.srcObject===window.remote && !a.paused && !a.muted && a.volume>0; };
"""

def run(base):
    reports = []
    def intercept(route):
        req = route.request
        path = urlsplit(req.url).path
        if path.startswith('/api/') or req.method != 'GET':
            if path.endswith('/projects') or path.endswith('/projects/'):
                data = {'projects':[{'id':'local','room_id':'local','metadata':{'role':'command_center'}}]}
            elif path.endswith('/live/session'):
                data = {'session':{'id':'local'}, 'transport':{'sdp':'local'}}
            elif path.endswith('/playback'):
                reports.append(req.post_data_json); data = {'accepted':True}
            else:
                data = {'accepted':True, 'jobs':[], 'user':{'id':'local'}}
            route.fulfill(json=data)
        elif urlsplit(req.url).netloc == urlsplit(base).netloc:
            route.continue_()
        else:
            route.abort()
    with tempfile.TemporaryDirectory() as folder:
        aiff = Path(folder)/'speech.aiff'
        subprocess.run(['say','-v','Kyoko','-o',str(aiff),'ちょっと待って。金曜日の午前に変えてください。'],check=True)
        pcm = subprocess.check_output(['ffmpeg','-loglevel','error','-i',str(aiff),'-ar','16000','-ac','1','-f','s16le','-'])
    with sync_playwright() as p:
        browser = p.chromium.launch(args=['--mute-audio'])
        page = browser.new_page(viewport={'width':1365,'height':768}, service_workers='block')
        page.route('**/*', intercept)
        page.route_web_socket('**/*', lambda sock: sock.connect_to_server()
                              if urlsplit(sock.url).netloc == urlsplit(base).netloc and '/_next/' in sock.url else None)
        page.add_init_script(INIT + PEER)
        page.goto(base.rstrip('/')+'/call', wait_until='domcontentloaded', timeout=60000)
        page.get_by_role('button', name='ダンに電話する').click(timeout=30000)
        page.wait_for_function('window.remote && window.playingAll()', timeout=15000)
        c = page.evaluate('window.micConstraints.audio')
        assert c == {'echoCancellation': True, 'noiseSuppression': True, 'autoGainControl': True}, c
        assert page.evaluate('sentTracks.length===1 && sentTracks[0]===micTrack'), 'マイクの音がそのまま送られていない'
        page.evaluate('startNoise(.05)')
        page.evaluate('b => {window.doneSpeaking=window.__say(b,16000)}', base64.b64encode(pcm).decode())
        stopped = page.evaluate('''() => new Promise(r => { let bad=0, n=0;
          const t=setInterval(()=>{ if(!window.playingAll()) bad++; if(++n>=60){clearInterval(t); r(bad);} },50); })''')
        assert stopped == 0, f'雑音か話し声でダンの声が止まった（{stopped}回）'
        page.evaluate('window.doneSpeaking')
        page.get_by_role('button', name='通話を終了', exact=True).first.click()
        page.wait_for_timeout(300)
        assert any(e['event']=='playing' for r in reports for e in r['entries']), '再生の記録がない'
        print('OK: 雑音と話し声の間もダンの声は止まらず、マイクはそのまま送られた', flush=True)
        browser.close()

if __name__ == '__main__':
    a = argparse.ArgumentParser(); a.add_argument('base'); run(a.parse_args().base)
