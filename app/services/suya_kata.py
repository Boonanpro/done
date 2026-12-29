"""スヤさんの動画のひな形と、見せる前の機械の検査。

値は4本目（77b55a1b）で直し終わった完成形。見た目・位置・音・締めはここから出し、話の選び方と画面の割り振りは
各回の組み立てが決める。点検表 talking-demo-editing/references/suya-checklist.md の「自動」の行を check() が調べる。

  k = Kata(素材の部屋の素材 {id: asset}, 取り込む関数 imp(path, 名前) -> asset_id)
  k.media(0, …) k.talk(…) k.question(…) k.topics(…) k.summary(…) k.small(…) k.title(…) k.ending(…)
  seq = k.sequence(元の sequence, 長さ)
段: 0 話す人 / 1 声 / 2 全画面の録画・題のぼかし / 3 左右分割・題の暗幕 / 4 / 5 話題の帯 / 6 話題 / 7 字幕と質問 /
    8 まとめの帯・大きい文字 / 9 案内 / 10 まとめの見出し / 11 効果音 / 12 曲
"""
import copy
import math
import re
import unicodedata
import uuid

r3=lambda x:round(x,3);uid=lambda:'sk_'+uuid.uuid4().hex[:12]
sh=lambda c,b,n,dy=0:dict(color=c,blur=b,dx=0,dy=dy,repeat=n)
TALK=dict(font='kozuka-heavy',fontSize=1.3,outlineWidth=1.1,textAlign='center',maxWidth=.94,y=.07)
ST=dict(
 S=dict(TALK,color='#FFFFFF',outlineColor='#111111',shadow=sh('rgba(0,0,0,1)',3,4)),
 M=dict(TALK,color='#000000',outlineColor='#ffffff',shadow=sh('rgba(255,255,255,1)',3,4)),
 topic=dict(textAlign='center',font='kozuka-heavy',color='#ffffff',y=.902,x=-.321,fontSize=.65,outlineColor='#101010',outlineWidth=0,maxWidth=.94,shadow=sh('rgba(0,0,0,0.89)',5,3,3)),
 center=dict(font='kaisei',fontSize=1.9,color='#FFFFFF',outlineWidth=0,shadow=sh('rgba(0,0,0,0.9)',4,3),textAlign='center',maxWidth=.95,y=.47,animation='none'),
 sum=dict(font='kozuka-heavy',fontSize=1.5,color='#FFE100',outlineWidth=1,outlineColor='#111111',textAlign='center',maxWidth=.96,y=.05,animation='none'),
 sumh=dict(font='kozuka-heavy',fontSize=.95,color='#FF2A2A',outlineWidth=1.7,outlineColor='#ffffff',textAlign='center',maxWidth=.96,y=.243,skew=-12,animation='none'),
 t1=dict(font='hiragino-w6',fontSize=1.25,color='#FFFFFF',outlineWidth=0,shadow=sh('rgba(0,0,0,0.92)',6,4),textAlign='center',maxWidth=.95,y=.66,animation='none'),
 t2=dict(font='kaisei',fontSize=2.7,color='#FFFFFF',outlineWidth=0,shadow=sh('rgba(0,0,0,0.92)',6,4),textAlign='center',maxWidth=.95,y=.47,animation='none'),
 t3=dict(font='kaisei',fontSize=1.9,color='#FFE400',outlineWidth=0,shadow=sh('rgba(0,0,0,0.92)',6,4),textAlign='center',maxWidth=.95,y=.2975,animation='none',x=.0043),
 link=dict(y=.1,fontSize=1.05,color='#ffd21f',animation='none'),
 sub=dict(font='kozuka-heavy',color='#FFE100',textAlign='center',maxWidth=.96,outlineWidth=1,fontSize=1.75,y=.09,outlineColor='#111111'))
HI=dict(y=dict(scale=1.25,color='#ffcb23',outlineWidth=2,outlineColor='#000000'),r=dict(scale=1.25,color='#ea2920',outlineWidth=0,outlineColor='#ffffff'))
AID=dict(top='edfc5f339892',band='0af284d3df05',icon='1a2af8507809',button='c63318a97ee4',lecture='d58ea0d4af54',endbg='b86059bf5438')
SE=dict(don=('68e74fc74ea4',1,3.54),drum=('f37c9348bd4b',.24,1.55),pop=('e5f155fe-2fd2-46fa-8947-68754a6e074c',.2,1.49),q=('61eb629e-ca0c-4ced-ba08-6f3a7b8182ae',.42,.81),big=('cabb7b23-7118-4eee-8b12-51d5940f8001',.16,.68),end=('d5dd97660457',.35,.816),kira=('8f3c8b548265',.5,1.73))
BGM=dict(open=('567f577cc296',.156,5.99),main=('4b7a6aef408e',.0515,1696.0),close=('2805acb548cf',.045,118.76))
VOICE=.95

def _plain(text):
    return re.sub(r'[\W_]', '', unicodedata.normalize('NFKC', text).casefold())


def spoken_start(words, phrase):
    """Word timestamps are seconds on the finished cut. Never interpolate inside a token."""
    term = _plain(phrase)
    pieces, starts = [], {}
    length = 0
    last = -1
    for word in words:
        part = _plain(word.get('word') or word.get('text') or '')
        if not part:
            continue
        t = float(word['start'])
        if not math.isfinite(t) or t < 0 or t < last:
            raise ValueError('カット後の発話時刻を確認してください')
        last = t
        starts[length] = t
        pieces.append(part)
        length += len(part)
    line = ''.join(pieces)
    hits = [t for i, t in starts.items() if term and line.startswith(term, i)]
    if len(hits) != 1:
        raise ValueError('発話の冒頭を一つに特定できません。該当箇所の単語と時刻を確認してください')
    return r3(hits[0])


def _emphasis_errors(clips, low, body):
    issues = []
    for c in clips:
        spec = c.get('ae_text') or {}
        at = c['timeline_start']
        label = c.get('label') or ''
        if not (spec or label.startswith(('大文字', '大きい文字', '極太文字')) or 'spoken_cue' in c):
            continue
        if at < body and 'spoken_cue' not in c:
            continue  # digest/title graphics have their own checks
        cue = c.get('spoken_cue') or {}
        name = ' '.join(spec.get('values') or []) or c.get('text') or label
        ident = f'{_at(at)} {name[:24]}'
        try:
            if _plain(cue['display']) != _plain(name):
                raise ValueError('表示語が変更された')
            expected = spoken_start(cue['words'], cue['phrase'])
        except (KeyError, TypeError, ValueError, AttributeError):
            issues.append(ident + ' 発話の単語と時刻を照合できない')
            continue
        delta = at - expected
        if abs(delta) > .1:
            issues.append(f'{ident} 発話は{_at(expected)}、{abs(delta):.2f}秒' + ('早い' if delta < 0 else '遅い'))
        if any(d['timeline_start'] < c['timeline_end']-.03 and d['timeline_end'] > at+.03 for d in low):
            issues.append(ident + ' 下の字幕が重なる')
    return issues


class Kata:
  def __init__(s,assets,imp):
    s.A=assets;s.imp=imp;s.O=[[] for _ in range(13)]
  def full(s,k):
    if k in s.A:return k
    c=[i for i in s.A if i.startswith(k)];assert len(c)==1,(k,c);return c[0]
  def put(s,ti,c):
    if ti<11:c['layer']={0:0,1:0,2:1,3:2,4:3,5:4,6:5,7:6,8:7,9:8,10:9}[ti]
    s.O[ti].append(c);return c
  def media(s,ti,a,b,aid,label,src=0,tf=(1,0,0),image=False,pop=False,**k):
    c=dict(id=uid(),asset_id=s.full(aid),timeline_start=r3(a),timeline_end=r3(b),source_start=r3(src),source_end=r3(src+b-a),fit='contain',label=label,volume=0,transform=dict(scale=tf[0],x=tf[1],y=tf[2]),**k)
    if image:c['kind']='image'
    if pop:
      z,x,y=tf;c['motion_keys']=[dict(t=0,scale=z*.965,x=x,y=y,ease='ease_out'),dict(t=.12,scale=z*1.008,x=x,y=y,ease='ease_out'),dict(t=.2,scale=z,x=x,y=y,ease='hold')]
    return s.put(ti,c)
  def img(s,ti,a,b,path,label,**k):return s.media(ti,a,b,s.imp(path,label),label,image=True,**k)
  def cap(s,ti,a,b,text,st,label=None,**k):
    c=dict(id=uid(),track='caption',text=text,timeline_start=r3(a),timeline_end=r3(b),style=copy.deepcopy(ST[st]));c['style'].update(k)
    if label:c['label']=label
    return s.put(ti,c)
  def talk(s,a,b,who,text,mid=None):
    """text の {y:語}{r:語} は大きくする語。2行目は mid 秒に出る"""
    t='';sp=[];i=0
    while i<len(text):
      if text[i]=='{':
        j=text.index('}',i);w=text[i+3:j];sp.append(dict(HI[text[i+1]],s=len(t),e=len(t)+len(w)));t+=w;i=j+1
      else:t+=text[i];i+=1
    c=s.cap(7,a,b,t,who)
    if who=='M':   # 聞き手の字幕は白いふち。黄色い語だけは黒いふち1つにする（外に白を重ねない）
      for x in sp:
        if x['color']==HI['y']['color']:x['shadow']=dict(ST['S']['shadow'])
    if sp:c['style']['colorSpans']=sp
    if '\n' in t and mid and a+.25<mid<b-.1:
      x,y=t.split('\n',1);c['style']['animation']='typewriter';c['words']=[dict(text=x+'\n',start=r3(a),end=r3(mid),timelineTimed=True),dict(text=y,start=r3(mid),end=r3(b),timelineTimed=True)]
    return c
  def emphasis(s,a,b,asset,text,template,words,*,spoken=None,prefix='',who='S',sound='pop',mid=None):
    """カット後の単語列から大文字と効果音の開始を決める。言い換えは spoken に実際の発言を渡す。"""
    words=[dict(word=w.get('word') or w.get('text'), start=w['start']) for w in words]
    cue=dict(display=text, phrase=spoken or text, words=words)
    t=spoken_start(words,cue['phrase'])
    if not a<=t<b:raise ValueError('指定区間内に発話の頭がありません')
    if prefix and t>a:s.talk(a,t,who,prefix,mid)
    c=s.media(8,t,b,asset,text,image=True,ae_text=dict(template=template,values=[text]),spoken_cue=cue)
    if sound:s.se(sound,t)
    return c
  def se(s,k,t,vol=None):
    a,v,d=SE[k];a=s.full(a);d=min(d,s.A[a]['metadata']['duration']);t=r3(t)
    if any(abs(c['timeline_start']-t)<.4 for c in s.O[11]):return
    s.O[11].append(dict(id=uid(),asset_id=a,timeline_start=t,timeline_end=r3(t+d),source_start=0,source_end=r3(d),volume=vol or v,role='sfx'))
  def bgm(s,k,a,b,src=0):
    i,v,d=BGM[k];i=s.full(i)
    while b-a>.03:
      e=min(b,a+d-src);s.O[12].append(dict(id=uid(),asset_id=i,timeline_start=r3(a),timeline_end=r3(e),source_start=r3(src),source_end=r3(src+e-a),volume=v,role='bgm'));a=e;src=0
  def closing(s,t,end):
    """締めの呼びかけ（LINE・チャンネル登録の話）の頭 t から最後まで流す曲。曲の終わりを動画の終わりに合わせる"""
    s.bgm('close',t,end,max(0,BGM['close'][2]-(end-t)))
  def center(s,a,b,text,note=False):
    """中央の明朝。note は会話字幕と一緒に出す短い補足"""
    return s.cap(8 if note else 7,a,b,text,'center','中央の明朝',**(dict(fontSize=1.45) if note else {}))
  def title(s,t,l1,l2,l3,bg,src,tf=(1.22,.089,.035)):
    s.media(0,t,t+3,bg,'タイトルの下',src,tf)
    s.put(2,dict(id=uid(),label='タイトルのぼかし',timeline_start=r3(t),timeline_end=r3(t+3),region=dict(x=0,y=0,width=1,height=1),style='gaussian',effect_strength=3))
    s.put(3,dict(id=uid(),label='タイトルの暗幕',timeline_start=r3(t),timeline_end=r3(t+3),region=dict(x=0,y=0,width=1,height=1),style='solid',effect_color='#000000',effect_opacity=.28))
    s.cap(4,t,t+3,l1,'t1','タイトル');s.cap(5,t,t+3,l2,'t2','タイトル');s.cap(7,t,t+3,l3,'t3','タイトル');s.se('don',t)
  def topics(s,L,end):
    s.media(5,L[0][0],end,AID['top'],'話題の帯とAIでセミリタイアのロゴ',image=True)
    for (a,t),(b,_) in zip(L,L[1:]+[(end,0)]):s.cap(6,a,b,t,'topic',**({} if len(t)<=11 else dict(fontSize=round(.65*11/len(t),3))))
  def question(s,a,b,path,t):s.img(7,a,b,path,'質問｜'+t);s.se('q',a)
  def summary(s,a,b,head,l1,l2):
    n=sum(1 if unicodedata.east_asian_width(x) in 'WFA' else .55 for x in head)
    s.media(8,a,b,AID['band'],'まとめテロップの帯',image=True);s.cap(9,a,b,l1+'\n'+l2,'sum','まとめ')
    s.cap(10,a,b,head,'sumh','まとめの見出し',x=round(-.465+n*.0205*.95/1.3,4));s.se('big',a)
  def small(s,a,b,path):
    t=a
    for d,o in((.067,.13),(.067,.35),(.067,.6),(.067,.85),(b-a-.536,1),(.067,.85),(.067,.6),(.067,.35),(.067,.13)):
      c=s.img(9,t,t+d,path,'LINE案内（この回のQR）');c['opacity']=o;t+=d
  def ending(s,t,band):
    s.media(0,t,t+10,AID['endbg'],'最後の案内の背景',image=True)
    c=s.img(3,t,t+5,band,'最後のLINE案内');c['motion_keys']=[dict(t=0,scale=.66,x=0,y=-.06,ease='ease_out'),dict(t=.25,scale=.8,x=0,y=-.06,ease='hold')]
    for x,y in((.29,.69),(.94,1.34),(1.59,5)):s.cap(7,t+x,t+y,'▼リンクは概要欄から▼','link')
    s.media(3,t+5,t+10,AID['icon'],'スヤのチャンネルのアイコン',image=True,pop=True)
    s.media(4,t+5.3,t+8.33,AID['button'],'チャンネル登録のボタン',tf=(1,0,.345))
    s.cap(7,t+5,t+10,'チャンネル登録・高評価・コメント\nお願いします','sub','登録・高評価・コメントのお願い');s.se('end',t);s.se('end',t+5)
    return r3(t+10)
  def sequence(s,base,T):
    q={k:copy.deepcopy(v) for k,v in base.items() if k!='tracks'};q['duration']=T
    q['tracks']=[dict(id='ln_'+uuid.uuid4().hex[:11],type='audio' if i in(1,11,12) else 'video',clips=sorted(o,key=lambda c:c['timeline_start'])) for i,o in enumerate(s.O)]
    for a,b in zip(q['tracks'][11]['clips'],q['tracks'][11]['clips'][1:]):   # 前の効果音の尻尾は次の音の頭で止める
      if a['timeline_end']>b['timeline_start']:a['timeline_end']=b['timeline_start'];a['source_end']=r3(a['source_start']+a['timeline_end']-a['timeline_start'])
    for i in(11,12):
      for c in q['tracks'][i]['clips']:c['layer']=i-10
    return q


def width(text):
  return sum(1 if unicodedata.east_asian_width(c) in 'WFA' else .55 for c in text)


def _at(t):
  return f'{int(t//60)}:{t%60:04.1f}'


def check(seq):
  """「自動」の行ごとの違反 {項目: [どこが・何が]}。空の並びなら合っている。"""
  bad={k:[] for k in ('duration','accent-timing','opening-music','title','caption-color','caption-lines','caption-overlap','suya-name','line-small',
                      'ending','music','sound-repeat','lanes','center-mincho')}
  tracks=seq.get('tracks') or [];end=seq.get('duration') or 0
  clips=[c for t in tracks for c in t.get('clips',[])]
  a=lambda c:c['timeline_start'];z=lambda c:c['timeline_end'];lab=lambda c:c.get('label') or ''
  asset=lambda c,key:str(c.get('asset_id') or '').startswith(key)
  st=lambda c:c['style'] if isinstance(c.get('style'),dict) else {}
  titles=[c for c in clips if lab(c)=='タイトル' and c.get('text')]
  t0=min(map(a,titles),default=None);t1=max(map(z,titles),default=None)
  # 予告の曲と題
  op=[c for c in clips if asset(c,BGM['open'][0])]
  if t0 is None:bad['title'].append('題がない')
  else:
    if not 25<=t0<=45:bad['opening-music'].append(f'予告が{t0:.0f}秒')
    if not op or min(map(a,op))>.1 or max(map(z,op))<t0-.1:bad['opening-music'].append('予告の終わりまで Typography Loop が続いていない')
    if not 2.4<=t1-t0<=4:bad['title'].append(f'題が{t1-t0:.1f}秒')
    if not any(asset(c,SE['don'][0]) and abs(a(c)-t0)<.15 for c in clips):bad['title'].append('題の出始めに「ドーン」がない')
    if not any(c.get('asset_id') and not lab(c).startswith('画面') and a(c)<=t0+.05 and z(c)>=t1-.05 and st(c)=={}
               and c.get('kind')!='image' for c in (tracks[0]['clips'] if tracks else [])):bad['title'].append('題の後ろに動く映像がない')
    if any(c.get('effect_opacity',0)>.4 for c in clips if c.get('region') and a(c)<t1 and z(c)>t0):bad['title'].append('題の後ろが暗すぎる')
  body=t1 or 0
  # 字幕
  low=[c for c in clips if c.get('text') and st(c).get('font')==TALK['font'] and st(c).get('y')==TALK['y'] and a(c)>=body]
  if end>900:bad['duration'].append(f'{_at(end)} 締めまで含めて15分を超える')
  bad['accent-timing']=_emphasis_errors(clips,low,body)
  keys=('color','outlineColor','fontSize','outlineWidth')
  forms=[tuple(ST[w][k] for k in keys) for w in 'SM']
  for c in low:
    if tuple(st(c).get(k) for k in keys) not in forms:bad['caption-color'].append(f"{_at(a(c))} {c['text'][:12]}")
    L=c['text'].split('\n')
    if len(L)>2 or max(map(width,L))>22:bad['caption-lines'].append(f"{_at(a(c))} {c['text'][:20]}")
    if len(c.get('words') or [])>2:bad['caption-lines'].append(f"{_at(a(c))} 細かく分けて出している")
  if not low:bad['caption-color'].append('本編に4本目と同じ書式の字幕がない')
  top=sorted(low+[c for c in clips if lab(c).startswith('質問') or lab(c)=='まとめ'],key=a)
  for i,c in enumerate(top):
    for d in top[i+1:]:
      if a(d)>=z(c)-.03:break
      if {c in low,d in low}!={False}:bad['caption-overlap'].append(f'{_at(a(d))} {(c.get("text") or lab(c))[:10]}／{(d.get("text") or lab(d))[:10]}')
  for c in clips:
    if 'スヤさん' in (c.get('text') or '') and c not in low:bad['suya-name'].append(f"{_at(a(c))} {c['text'][:16]}")
  # 中央の明朝（題を除く）。5分を超える本編で0か所にしない
  mid=[c for c in clips if c.get('text') and st(c).get('font')==ST['center']['font'] and lab(c)!='タイトル' and a(c)>=body]
  if end-body>300 and not mid:bad['center-mincho'].append('中央の明朝が1つもない')
  for c in mid:   # 真ん中か、通常字幕の位置か。その間は配置ミスに見える
    if .15<st(c).get('y',.47)<.42:bad['center-mincho'].append(f'{_at(a(c))} 中央の明朝が真ん中より下に外れている')
  # 案内と締め
  small=sorted((a(c),z(c)) for c in clips if 'LINE' in lab(c) and '案内' in lab(c) and a(c)>=body and z(c)<end-12)
  runs=[]
  for x,y in small:
    if runs and x-runs[-1][1]<.2:runs[-1][1]=max(y,runs[-1][1])
    else:runs.append([x,y])
  if sum(7<=y-x<=14 for x,y in runs)<3:bad['line-small'].append('約10秒の案内が3回に足りない')
  if not any(asset(c,AID['button']) and z(c)>end-6 for c in clips):bad['ending'].append('最後に登録のお願いがない')
  if not any('案内' in lab(c) and end-11<a(c)<end-7 for c in clips):bad['ending'].append('登録のお願いの前にQRの案内がない')
  # 音
  bg=sorted((c for c in clips if c.get('role')=='bgm'),key=a);t=0
  for c in bg:
    if a(c)>t+.6 and not (t0 is not None and t>=t0-.1 and a(c)<=t1+.2):bad['music'].append(f'{_at(t)} から曲が途切れる')
    t=max(t,z(c))
  if bg and not any(asset(c,BGM['close'][0]) and a(c)<=end-20 and z(c)>=end-.6 for c in bg):bad['music'].append('締めの曲（オトコンテナの Viral Path）が最後の20秒以上に入っていない')
  if t<end-.6:bad['music'].append(f'{_at(t)} で曲が終わる')
  if {str(c['asset_id'])[:12] for c in bg if a(c)<(t0 or 0)}&{str(c['asset_id'])[:12] for c in bg if a(c)>=body-1}:bad['music'].append('予告と本編が同じ曲')
  se=sorted((c for c in clips if c.get('role')=='sfx'),key=a)
  for c,d in zip(se,se[1:]):
    if a(c)>=body and c['asset_id']==d['asset_id'] and any(asset(c,SE[k][0]) for k in('drum','big','don')) and a(d)-a(c)<3:bad['sound-repeat'].append(f'{_at(a(d))} 同じ強い音が{a(d)-a(c):.1f}秒で続く')
  # 段
  if len(tracks)>13:bad['lanes'].append(f'{len(tracks)}段ある')
  t=0
  for c in sorted(tracks[0]['clips'] if tracks else [],key=a):
    if a(c)>t+.04:bad['lanes'].append(f'{_at(t)} に映像の抜け')
    t=max(t,z(c))
  if t<end-.1:bad['lanes'].append(f'{_at(t)} で映像が終わる')
  return bad


# サムネ（1920x1080）。公開した2本目「予算100万／会社を買う」をみきさんが仕上げた時の値。y は文字の下の線。
THUMB=dict(
 top=dict(font='hiragino-w8',size=145.5,fill='#ffe400',stroke='#000000',stroke_width=4.91,letter_spacing=-2.03,y=173.7,shadow=dict(blur=8.5,opacity=.75)),
 main=dict(font='hiragino-w8',size=263.4,fill='#ffffff',stroke='#000000',stroke_width=15.22,letter_spacing=-25.97,y=1004.9,shadow=dict(blur=14.5,opacity=.75)),
 card=dict(x=76,y=238,w=1768,h=490,radius=30),lines='2128f543f4da')


def thumb_width(p):
  """サムネの文字の横幅の見積もり。半角は全角の約0.68倍。"""
  t=p.get('text','').strip();n=sum(1 if unicodedata.east_asian_width(c) in 'WFA' else .68 for c in t)
  return n*p.get('size',0)+max(0,len(t)-1)*(p.get('letter_spacing') or 0)


def thumb_text(top,main):
  """上下に文字がある案の2行。真ん中にそろえた部品を返す。実物の札は THUMB['card'] の位置に置く。"""
  out=[]
  for k,t in (('top',top),('main',main)):
    p=dict(copy.deepcopy(THUMB[k]),id=k,type='text',text=t);p['x']=round(960-thumb_width(p)/2,1);out.append(p)
  return out


def _thumb_layout(d):
  """上下2行の案が型どおりか。3行以上・1行の案は調べない。"""
  T=[p for p in d.get('parts',[]) if p.get('type')=='text' and not p.get('hidden') and re.search(r'\w',p.get('text','')) and p.get('size',0)>=120]
  if len(T)!=2:return []
  a,b=sorted(T,key=lambda p:p.get('y',0));bad=[]
  if (a.get('fill','').lower(),b.get('fill','').lower())!=('#ffe400','#ffffff'):bad.append('色が上=黄・下=白でない')
  if a.get('font')!='hiragino-w8' or b.get('font')!='hiragino-w8':bad.append('書体が hiragino-w8 でない')
  if a['size']>=b['size']*.85:bad.append('上の文字が下と同じくらい大きい')
  if not (a.get('stroke_width') or b.get('stroke_width')):  # 黒地に文字だけの案（縁なし）は左右の端をそろえる
    if abs(a.get('x',0)-b.get('x',0))>40 or abs(thumb_width(a)-thumb_width(b))>120:bad.append('2行の左右の端がそろっていない')
    return bad
  for n,p,k in (('上',a,.06),('下',b,.08)):
    if (p.get('stroke_width') or 0)>p['size']*k:bad.append(n+'の文字の黒縁が太い')
    if abs(p.get('x',0)+thumb_width(p)/2-960)>110:bad.append(n+'の文字が真ん中にない')
  if a.get('y',0)>260 or b.get('y',0)<900:bad.append('上下の文字の位置が型と違う')
  return bad


def check_thumbnails(docs):
  """サムネの「自動」の行。docs はその動画の案の部品（控えに回した物は除く）。"""
  bad={'thumb-name':[],'thumb-two':[],'thumb-layout':[]}
  seen=[tuple(sorted(re.sub(r'\s','',p['text']) for p in d.get('parts',[]) if p.get('type')=='text' and not p.get('hidden'))) for d in docs]
  for i,d in enumerate(docs):
    bad['thumb-layout']+=[f'案{i+1} '+x for x in _thumb_layout(d)]
    for p in d.get('parts',[]):
      if p.get('type')=='text' and not p.get('hidden') and 'スヤさん' in p.get('text',''):bad['thumb-name'].append(p['text'][:16])
  if len(set(seen))<2:bad['thumb-two'].append('言葉の違う案が2つない')
  return bad
