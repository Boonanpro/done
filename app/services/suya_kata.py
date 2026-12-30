"""スヤさんの動画のひな形と、見せる前の機械の検査。スヤさん以外の動画では使わない。

値は4本目（77b55a1b）で直し終わった完成形。見た目・位置・音・締めはここから出し、話の選び方と画面の割り振りは
各回の組み立てが決める。点検表 talking-demo-editing/references/suya-checklist.md の「自動」の行を check() が調べる。

  k = Kata(素材の部屋の素材 {id: asset}, 取り込む関数 imp(path, 名前) -> asset_id, case='suya-youtube')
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
from functools import lru_cache
from pathlib import Path

r3=lambda x:round(x,3);uid=lambda:'sk_'+uuid.uuid4().hex[:12]
sh=lambda c,b,n,dy=0:dict(color=c,blur=b,dx=0,dy=dy,repeat=n)
TALK=dict(font='kozuka-heavy',fontSize=1.3,outlineWidth=1.1,textAlign='center',maxWidth=.94,y=.07)
ST=dict(
 S=dict(TALK,color='#FFFFFF',outlineColor='#111111',shadow=sh('rgba(0,0,0,1)',3,4)),
 M=dict(TALK,color='#000000',outlineColor='#ffffff',shadow=sh('rgba(255,255,255,1)',3,4)),
 topic=dict(textAlign='center',font='kozuka-heavy',color='#ffffff',y=.8954,x=-.32005,fontSize=.89,outlineColor='#101010',outlineWidth=0,maxWidth=.94,shadow=sh('rgba(0,0,0,0.89)',5,3,3)),
 center=dict(font='kaisei',fontSize=TALK['fontSize'],color='#FFFFFF',outlineWidth=0,shadow=sh('rgba(0,0,0,0.9)',4,3),textAlign='center',maxWidth=.95,y=.47,animation='none'),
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


# The usual 1920×1080 topic plate excludes the yellow stripe. Coordinates
# are pixel edges, from the top left. The editor anchors a caption at its bottom.
TOPIC_BOX = (50, 35, 641, 127)


def band_cell(box, ink_size):
    """Fit a cropped glyph mask to a cell's clear rectangle (exclude border/sloped ends)."""
    l, t, r, b = box
    w, h = ink_size
    if min(w, h, r-l, b-t) <= 0:
        raise ValueError('文字と枠の寸法を確認してください')
    scale = min((r-l)*.92/w, (b-t)*.76/h)
    x, y = round((l+r-w*scale)/2), round((t+b-h*scale)/2)
    return dict(box=list(box), ink=[x, y, x+round(w*scale), y+round(h*scale)])


def measure_cell(box, mask):
    """White ink on a black full-frame mask, one label per mask, after motion settles."""
    ink = mask.convert('L').point(lambda v: 255 if v >= 128 else 0).getbbox()
    if not ink:
        raise ValueError('帯の文字を読み取れません')
    return dict(box=list(box), ink=list(ink))


def title_band(clip, cells):
    """Bind measured panel edges to the rendered asset. [] means a title without a strip."""
    clip['title_band'] = dict(asset_id=clip['asset_id'], cells=copy.deepcopy(cells))


def _band_errors(clip):
    data = clip.get('title_band') or {}
    cells = data.get('cells')
    if not isinstance(cells, list) or not clip.get('asset_id') or data.get('asset_id') != clip['asset_id']:
        return ['題の帯の各欄を計測していないか、題の素材が変わった']
    errors = []
    for i, cell in enumerate(cells, 1):
        try:
            l, t, r, b = cell['box']
            x, y, u, v = cell['ink']
            w, h = r-l, b-t
            if not (0 <= l < x < u < r and 0 <= t < y < v < b
                    and min(x-l, r-u) >= .025*w and min(y-t, b-v) >= .06*h
                    and v-y >= .45*h and abs(x+u-l-r) <= .12*h and abs(y+v-t-b) <= .1*h):
                errors.append(f'題の帯の{i}欄目の文字の大きさ・余白を確認')
        except (KeyError, ValueError, TypeError):
            errors.append(f'題の帯の{i}欄目を計測できない')
    return errors


def topic_style(text):
    """Use the visible ink of Kozuka H. Keep a conservative fallback off the editing Mac."""
    if not text.strip() or len(text.splitlines()) != 1 or text != text.strip():
        raise ValueError('左上の札は前後の空白を除いた1行にしてください')
    left, top, right, bottom = TOPIC_BOX
    font = _topic_font()
    if font is None:
        units = sum(1 if unicodedata.east_asian_width(c) in 'WFA' else .9 for c in text)
        shift = 0
    else:
        advance = font.getlength(text)
        bounds = font.getmask(text).getbbox()
        if not bounds:
            raise ValueError('左上の札の文字が見えません')
        start = font.getbbox(text)[0]
        units = advance / font.size
        shift = (advance - 2*start - bounds[0] - bounds[2]) / (2*font.size)
    px = min(50, math.floor((right-left-44)/units))
    if px < 39:
        raise ValueError('左上の札を短くしてください ' + text)
    # CaptionLayer uses a 1.28 line box and an anchor measured up from the bottom.
    return dict(fontSize=r3(px/(1080*.052)), x=round(((left+right)/2+shift*px)/1920-.5, 5),
                y=round(1-((top+bottom)/2+.64*px)/1080, 5))


@lru_cache(maxsize=1)
def _topic_font():
    from PIL import ImageFont
    path = Path.home() / 'Library/Application Support/Adobe/CoreSync/plugins/livetype/.w/.21542.otf'
    try:
        font = ImageFont.truetype(str(path), 100)
        if font.getname() == ('Kozuka Gothic Pr6N', 'H'):
            return font
    except OSError:
        pass
    return None


def _ranges(clips):
    """フェードで分けた画像も、連続して見える時間で数える。"""
    runs = []
    for x, y in sorted((c['timeline_start'], c['timeline_end']) for c in clips):
        if runs and x <= runs[-1][1] + .001:
            runs[-1][1] = max(y, runs[-1][1])
        else:
            runs.append([x, y])
    return runs


def _small_qr(c):
    return (c.get('label') or '').startswith('LINE案内（この回のQR）')


def _spoken_qr(c):
    label = c.get('label') or ''
    return label.startswith('LINE案内｜') and 'QR' in label


def _logo_off(c):
    crop = c.get('crop') or {}
    return .30 <= crop.get('right', 0) <= .50 and not any(crop.get(k) for k in ('top', 'left', 'bottom'))


def _topic_plate_parts(plate, windows):
    """右だけを隠し、同じ章が続く間も左の札は残す。"""
    a, b = plate['timeline_start'], plate['timeline_end']
    points = [a] + [t for run in windows for t in run if a < t < b] + [b]
    for i, (x, y) in enumerate(zip(points, points[1:])):
        part = dict(plate, timeline_start=x, timeline_end=y, source_end=r3(y-x))
        if i:
            part['id'] = uid()
        if any(u <= x < v for u, v in windows):
            part.update(label='話題の帯（QRの間はロゴなし）',
                        crop=dict(left=0, top=0, right=.30, bottom=0))
        yield part


def _layout_errors(clips, bad):
    plates = [c for c in clips if str(c.get('asset_id') or '').startswith(AID['top'])]
    frames = _ranges(p for p in plates if _pose(p.get('transform') or {}) == (1, 0, 0)
                     and not p.get('motion_keys') and (not any((p.get('crop') or {}).values()) or _logo_off(p)))
    topics = []
    for c in clips:
        label = c.get('label') or ''
        at = c['timeline_start']
        name = _at(at)
        if 'title_band' in c or label.startswith(('タイトル｜', '題の帯')):
            bad['title-band'].extend(name+' '+reason for reason in _band_errors(c))
        style = c.get('style')
        if not isinstance(style, dict):
            continue
        if label != '左上の話題' and not (c.get('text') and (style.get('y') or 0) > .80
                                      and (style.get('x') or 0) < -.15):
            continue
        topics.append(c)
        try:
            expected = topic_style(c.get('text') or '')
            valid = (style.get('font') == ST['topic']['font'] and style.get('textAlign') == 'center'
                     and not style.get('letterSpacing') and style.get('maxWidth', .88) >= .30
                     and abs(style['fontSize'] - expected['fontSize']) <= .02
                     and abs(style['x'] - expected['x'])*1920 <= 4
                     and abs(style['y'] - expected['y'])*1080 <= 3)
        except (KeyError, ValueError, TypeError):
            valid = False
        if not valid:
            bad['topic-layout'].append(name+' 左上の札の文字の大きさ・位置 '+(c.get('text') or '')[:18])
        if not any(x <= at+.03 and y >= c['timeline_end']-.03 for x, y in frames):
            bad['topic-layout'].append(name+' 文字の下に所定の枠がない')
    if plates and not topics:
        bad['topic-layout'].append('左上の枠に文字がない')


def _pose(tf):
    return tf.get('scale', 1), tf.get('x', 0), tf.get('y', 0)


def _target(scale, face, right):
    # Offset to the centre (or the left third for an insert), limited by the crop.
    limit = (scale-1)/2
    x = (.28 if right else .5)-.5-(face-.5)*scale
    return r3(max(-limit, min(limit, x)))


def portrait(parts, face_x, *, scale=1.28, ramp=0, right=None):
    """Frame a continuous reaction once. face_x is measured in the uncropped shot."""
    if not parts or not (0 <= face_x <= 1 and scale > 1 and ramp >= 0):
        raise ValueError('寄る範囲、顔の位置、倍率、時間を確認してください')
    start = parts[0]['timeline_start']
    if ramp > parts[-1]['timeline_end']-start:
        raise ValueError('寄りが場面より長くなっています')
    def pose(t):
        z = r3(1+(scale-1)*min(t/ramp, 1)) if ramp else scale
        return dict(scale=z, x=_target(z, face_x, right), y=0)
    for c in parts:
        a = c['timeline_start']-start
        b = c['timeline_end']-start
        c['portrait'] = dict(face_x=face_x, right=right['id'] if right else None)
        c['transform'] = pose(a)
        c.pop('motion_keys', None)
        if a < ramp-.0005:
            c['motion_keys'] = [dict(t=0, ease='linear', **pose(a)),
                                dict(t=r3(min(b, ramp)-a), ease='hold', **pose(min(b, ramp)))]


def _camera_errors(tracks):
    if not tracks:
        return []
    inserts = {c['id']: c for t in tracks[1:] if t.get('type') == 'video'
               for c in t['clips'] if c.get('id') and c.get('asset_id')
               and not str(c['asset_id']).startswith(AID['top']) and c.get('opacity', 1) > 0
               and not (c.get('label') or '').startswith(('LINE案内', '最後のLINE案内'))}
    errors = []
    last = None
    for c in sorted(tracks[0]['clips'], key=lambda clip: clip['timeline_start']):
        label = c.get('label') or ''
        if (not c.get('asset_id') or c.get('kind') == 'image' or
                label.startswith(('タイトル', '冒頭の名乗り', '予告', '画面録画'))):
            last = None
            continue
        a, b = c['timeline_start'], c['timeline_end']
        poses = [_pose(c.get('transform') or {})]+[_pose(k) for k in c.get('motion_keys') or []]
        spec = c.get('portrait') or {}
        face, side = spec.get('face_x'), spec.get('right')
        if last and last[0] == c['asset_id'] and abs(last[1]-a) <= .04 and last[3] == side:
            z, x, _ = last[2]
            if z > 1 and poses[0][0] > 1 and (abs(z-poses[0][0]) > .001 or abs(x-poses[0][1]) > .001):
                errors.append(_at(a)+' 寄ったまま倍率か横位置が跳ねる')
        last = c['asset_id'], b, poses[-1], side
        if max(z for z, _, _ in poses) <= 1:
            continue
        if any(abs(x-x2) > .001 and abs(z-z2) < .001
               for (z, x, _), (z2, x2, _) in zip(poses, poses[1:])):
            errors.append(_at(a)+' 同じ倍率のまま左右に動く')
        if side:
            d = inserts.get(side)
            if (not d or d['timeline_start'] > a+.033 or d['timeline_end'] < b-.033
                    or any(p.get('x', 0) <= 0 for p in (d.get('motion_keys') or [d.get('transform') or {}]))):
                errors.append(_at(a)+' 人物を左へ寄せている間に右の素材がない')
        if not isinstance(face, (int, float)) or not 0 <= face <= 1:
            errors.append(_at(a)+' 寄りの基準にした顔の位置が不明')
            continue
        if any(abs(x-_target(z, face, side)) > .001 for z, x, _ in poses):
            errors.append(_at(a)+' 寄りの途中で基準から左右にずれる')
        z, x, _ = max(poses)
        if abs(.5+(face-.5)*z+x-(.28 if side else .5)) > .06:
            errors.append(_at(a)+' 寄った時の顔の位置を確認')
    return errors


class Kata:
  def __init__(s,assets,imp,case=None):
    if case!='suya-youtube':
      raise ValueError('このひな形はスヤさんの動画だけの物です。スヤさんの動画なら case="suya-youtube" を渡す。'
                       'ほかの人の動画は、その人の案件の決まり（talking-demo-editing/references/）から組む')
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
    return s.cap(8 if note else 7,a,b,text,'center','中央の明朝')
  def title(s,t,l1,l2,l3,bg,src,tf=(1.22,.089,.035)):
    s.media(0,t,t+3,bg,'タイトルの下',src,tf)
    s.put(2,dict(id=uid(),label='タイトルのぼかし',timeline_start=r3(t),timeline_end=r3(t+3),region=dict(x=0,y=0,width=1,height=1),style='gaussian',effect_strength=3))
    s.put(3,dict(id=uid(),label='タイトルの暗幕',timeline_start=r3(t),timeline_end=r3(t+3),region=dict(x=0,y=0,width=1,height=1),style='solid',effect_color='#000000',effect_opacity=.28))
    s.cap(4,t,t+3,l1,'t1','タイトル');s.cap(5,t,t+3,l2,'t2','タイトル');s.cap(7,t,t+3,l3,'t3','タイトル');s.se('don',t)
  def topics(s,L,end):
    styles=[topic_style(text) for _,text in L]
    s.media(5,L[0][0],end,AID['top'],'話題の帯とAIでセミリタイアのロゴ',image=True)
    for (a,t),(b,_),style in zip(L,L[1:]+[(end,0)],styles):
      s.cap(6,a,b,t,'topic','左上の話題',**style)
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
    s.img(3,t,t+5,band,'最後のLINE案内',tf=(.62,0,-.06))
    for x,y in((.29,.69),(.94,1.34),(1.59,5)):s.cap(7,t+x,t+y,'▼リンクは概要欄から▼','link')
    s.media(3,t+5,t+10,AID['icon'],'スヤのチャンネルのアイコン',image=True,pop=True)
    s.media(4,t+5.3,t+8.33,AID['button'],'チャンネル登録のボタン',tf=(1,0,.345))
    s.cap(7,t+5,t+10,'チャンネル登録・高評価・コメント\nお願いします','sub','登録・高評価・コメントのお願い');s.se('end',t);s.se('end',t+5)
    return r3(t+10)
  def sequence(s,base,T):
    q={k:copy.deepcopy(v) for k,v in base.items() if k!='tracks'};q['duration']=T
    q['tracks']=[dict(id='ln_'+uuid.uuid4().hex[:11],type='audio' if i in(1,11,12) else 'video',clips=sorted(o,key=lambda c:c['timeline_start'])) for i,o in enumerate(s.O)]
    windows = _ranges(c for track in q['tracks'] for c in track['clips']
                      if _small_qr(c) or _spoken_qr(c))
    if windows:
      q['tracks'][5]['clips'] = [
          part for c in q['tracks'][5]['clips']
          for part in (_topic_plate_parts(c, windows)
                       if c.get('label') == '話題の帯とAIでセミリタイアのロゴ' else [c])]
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
  bad={k:[] for k in ('accent-timing','opening-music','title','caption-color','caption-lines','caption-overlap','suya-name','line-small',
                      'ending','music','sound-repeat','lanes','center-mincho','topic-layout','title-band','camera')}
  tracks=seq.get('tracks') or [];end=seq.get('duration') or 0
  clips=[c for t in tracks for c in t.get('clips',[])]
  a=lambda c:c['timeline_start'];z=lambda c:c['timeline_end'];lab=lambda c:c.get('label') or ''
  asset=lambda c,key:str(c.get('asset_id') or '').startswith(key)
  st=lambda c:c['style'] if isinstance(c.get('style'),dict) else {}
  titles=[c for c in clips if lab(c)=='タイトル' and c.get('text')]
  t0=min(map(a,titles),default=None);t1=max(map(z,titles),default=None)
  _layout_errors(clips,bad)
  bad['camera']=_camera_errors(tracks)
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
  mid=[c for c in clips if c.get('text') and (lab(c)=='中央の明朝' or (st(c).get('font')==ST['center']['font'] and not lab(c).startswith('タイトル') and a(c)>=body))]
  if end-body>300 and not mid:bad['center-mincho'].append('中央の明朝が1つもない')
  for c in mid:   # 真ん中か、通常字幕の位置か。その間は配置ミスに見える
    if st(c).get('fontSize')!=TALK['fontSize'] or st(c).get('font')!=ST['center']['font']:
      bad['center-mincho'].append(f'{_at(a(c))} 中央の明朝は補足も会話字幕と同じ大きさ')
    if min(abs((st(c).get('y') or 0)-y) for y in (ST['center']['y'], TALK['y']))>.02:bad['center-mincho'].append(f'{_at(a(c))} 中央の明朝が所定の位置から外れている')
  # 案内と締め
  runs = _ranges(c for c in clips if _small_qr(c) and a(c)>=body and z(c)<=end-10)
  plates = [c for c in clips if asset(c,AID['top'])]
  hidden = _ranges(p for p in plates if _logo_off(p))
  if len(runs)<3:
    bad['line-small'].append('本編の定期案内が3回に足りない')
  if runs and runs[0][0]>240:
    bad['line-small'].append('最初の案内が開始4分を過ぎている')
  for x,y in runs:
    if not 15<=round(y-x,3)<=30:
      bad['line-small'].append(_at(x)+' 定期案内は15〜30秒')
    if (not any(u<=x+.001 and v>=y-.001 for u,v in hidden)
        or any(a(p)<y-.001 and z(p)>x+.001 and not _logo_off(p) for p in plates)):
      bad['line-small'].append(_at(x)+' 左の帯を残して右上のロゴを隠す')
  windows = _ranges(c for c in clips if _small_qr(c) or _spoken_qr(c))
  for x,y in hidden:
    if not any(u<=x+.001 and v>=y-.001 for u,v in windows):
      bad['line-small'].append(_at(x)+' 案内の前後で右上のロゴを戻す')
  for c in clips:
    if lab(c)=='最後のLINE案内':
      keys = c.get('motion_keys') or []
      if len({_pose(k) for k in keys})>1:
        bad['ending'].append(_at(a(c))+' 締めのQRは位置と大きさを固定する')
  if not any(asset(c,AID['button']) and z(c)>end-6 for c in clips):bad['ending'].append('最後に登録のお願いがない')
  if not any(lab(c)=='最後のLINE案内' and end-11<a(c)<end-7 for c in clips):bad['ending'].append('登録のお願いの前にQRの案内がない')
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
