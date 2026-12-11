"""Exercise /call with synthetic local media only, measuring the speaker graph in muted Chromium."""
import argparse
import base64
import json
import subprocess
import tempfile
from pathlib import Path
from urllib.parse import urlsplit

from playwright.sync_api import sync_playwright
from voice_goal_call import INIT

PEER = r"""
localStorage.setItem('done-token', 'local-playback-test');
window.RTCPeerConnection = class {
  iceGatheringState = 'complete';
  createDataChannel() { return this.channel = new EventTargetWithSend(); }
  addTrack(track) { return {replaceTrack: async t => {track=t;}}; }
  async createOffer(){return {type:'offer',sdp:'local'};}
  async setLocalDescription(offer){ this.localDescription=offer; }
  async setRemoteDescription(){
    const ctx=window.__mixCtx, dest=ctx.createMediaStreamDestination();
    const tone=ctx.createOscillator(), gain=ctx.createGain();
    gain.gain.value=0; tone.frequency.value=730;
    tone.connect(gain).connect(dest); tone.start();
    window.reply = (seconds=.42) => {
      gain.gain.setValueAtTime(.1,ctx.currentTime);
      gain.gain.setValueAtTime(0,ctx.currentTime+seconds);
    };
    let energy=0;
    const receiver={getStats:async()=>{energy+=gain.gain.value**2*.25;
      return [{type:'inbound-rtp',totalAudioEnergy:energy}];}};
    this.ontrack({track:dest.stream.getAudioTracks()[0],streams:[dest.stream],receiver});
    this.channel.onmessage({data:'{"type":"session.started"}'});
  }
  close(){}
};
class EventTargetWithSend extends EventTarget { readyState='open'; send(){} close(){} }
const connect=AudioNode.prototype.connect;
window.peaks=[];
AudioNode.prototype.connect=function(dest,...rest){
  if (this instanceof MediaStreamAudioSourceNode && dest instanceof AudioWorkletNode
      && dest.numberOfInputs===1) window.cutRemote=()=>this.disconnect(dest);
  if (this instanceof DynamicsCompressorNode && dest===this.context.destination){
    window.speakerCtx=this.context;
    const meter=this.context.createAnalyser(); meter.fftSize=512;
    connect.call(this,meter);
    const samples=new Float32Array(512);
    setInterval(()=>{meter.getFloatTimeDomainData(samples);
      if(samples.some(x=>Math.abs(x)>.012)) window.peaks.push(performance.now());
    },15);
  }
  return connect.call(this,dest,...rest);
};
window.startNoise=(level)=>{
  const ctx=window.__mixCtx, buf=ctx.createBuffer(1,48000,48000);
  let seed=1, slow=0;
  const channel=buf.getChannelData(0);
  for(let i=0;i<channel.length;i++){
    seed=(Math.imul(seed,1664525)+1013904223)>>>0;
    const n=seed/2147483648-1; slow=.8*slow+.2*n;
    channel[i]=level*(n+1.375*slow);
  }
  const src=ctx.createBufferSource(); src.buffer=buf; src.loop=true; src.connect(window.__mixDest);src.start();
};
"""

def start_speech(page):
    with tempfile.TemporaryDirectory() as folder:
        aiff=Path(folder)/'speech.aiff'
        subprocess.run(['say','-v','Kyoko','-o',str(aiff),'ちょっと待って。金曜日の午前に変えてください。'],check=True)
        pcm=subprocess.check_output(['ffmpeg','-loglevel','error','-i',str(aiff),'-ar','16000','-ac','1','-f','s16le','-'])
    page.evaluate('b => {window.doneSpeaking=window.__say(b,16000)}', base64.b64encode(pcm).decode())

def run(base, case):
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
                reports.append(req.post_data_json)
                data = {'accepted':True}
            else:
                data = {'probability':1, 'accepted':True, 'jobs':[], 'user':{'id':'local'}}
            route.fulfill(json=data)
        elif urlsplit(req.url).netloc == urlsplit(base).netloc:
            route.continue_()
        else:
            route.abort()
    with sync_playwright() as p:
        browser=p.chromium.launch(args=['--mute-audio'])
        page=browser.new_page(viewport={'width':1365,'height':768},service_workers='block')
        page.route('**/*',intercept)
        page.route_web_socket('**/*',lambda sock: sock.connect_to_server()
                              if urlsplit(sock.url).netloc == urlsplit(base).netloc and '/_next/' in sock.url else None)
        page.add_init_script(INIT + PEER)
        page.goto(base.rstrip('/')+'/call',wait_until='domcontentloaded',timeout=30000)
        page.get_by_role('button',name='ダンに電話する').click(timeout=20000)
        page.wait_for_function('window.reply && window.speakerCtx',timeout=15000)
        page.evaluate('level => startNoise(level)', .05 if case=='fan' else .016)
        page.wait_for_timeout(4200)
        if case in ('noise','fan'):
            page.evaluate('peaks.length=0; reply()')
            page.wait_for_timeout(850)
            assert page.evaluate('peaks.length')>0, '雑音だけで返事の出力が止まった'
            start_speech(page)
            page.wait_for_timeout(480)
            page.evaluate('peaks.length=0; reply()')
            page.wait_for_timeout(480)
            assert page.evaluate('peaks.length')==0, '話している間に返事が割り込んだ'
            page.evaluate('window.doneSpeaking')
            page.wait_for_function('peaks.length>0',timeout=4500)
        else:
            page.evaluate('speakerCtx.suspend()' if case=='fallback' else 'cutRemote()')
            page.evaluate('reply(3)')
            page.wait_for_function("Array.from(document.querySelectorAll('audio')).some(a=>a.srcObject && !a.paused && !a.muted)", timeout=2500)
            page.wait_for_function('window.__aiLevel() > .015', timeout=900)
            start_speech(page)
            page.wait_for_function("document.querySelector('audio').muted", timeout=900)
            page.evaluate('window.doneSpeaking')
            page.wait_for_function("!document.querySelector('audio').muted", timeout=4500)
        page.get_by_role('button',name='通話を終了',exact=True).first.click()
        page.wait_for_timeout(250)
        assert reports and all(r['session_id']=='local' for r in reports), '通話番号付きの再生記録がない'
        events=[e for r in reports for e in r['entries']]
        if case in ('noise','fan'):
            assert any(e['event']=='start' for e in events)
            assert any(e['event']=='release' for e in events)
        else:
            reason='context' if case=='fallback' else 'silent-graph'
            assert any(e['event']==reason and e['path']=='element' for e in events)
        print(case, 'OK',flush=True)
        browser.close()

if __name__=='__main__':
    args=argparse.ArgumentParser()
    args.add_argument('base')
    args.add_argument('case',choices=['noise','fan','fallback','silent-graph'])
    a=args.parse_args()
    run(a.base,a.case)
