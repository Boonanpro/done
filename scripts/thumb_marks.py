# サムネに重ねる太い手描きの丸（ring）と曲がる矢印（arrow）。余白を詰めた透明な絵と置く位置（x, y）を返すので、
# thumbnail_doc.add_image_asset で素材にして部品に足す。座標はサムネの画素（1920×1080）。使い方の決まりは talk-script/thumbnail.md
import math,sys
from PIL import Image,ImageDraw,ImageFilter,ImageChops
S=3
def grow(m,r):  # 縁: 形を r だけ外へ太らせる
    big=Image.new('L',m.size,0);d=ImageDraw.Draw(big)
    import numpy as np, cv2
    a=np.asarray(m);k=cv2.getStructuringElement(cv2.MORPH_ELLIPSE,(2*r+1,2*r+1));return Image.fromarray(cv2.dilate(a,k))
def finish(m,fill,edge,ew,line=None,lw=0,sh=150,blur=9,dy=6):
    pad=int((ew+lw+blur*2+dy)*S)
    M=Image.new('L',(m.width+2*pad,m.height+2*pad),0);M.paste(m,(pad,pad))
    e=grow(M,int(ew*S));o=grow(M,int((ew+lw)*S)) if lw else e
    im=Image.new('RGBA',M.size,(0,0,0,0))
    s=Image.new('L',M.size,0);s.paste(o,(0,int(dy*S)));s=s.filter(ImageFilter.GaussianBlur(blur*S)).point(lambda v:v*sh//255)
    im.paste((0,0,0,255),(0,0),s)
    def lay(c,k):
        L=Image.new('RGBA',M.size,c);L.putalpha(k);im.alpha_composite(L)
    if lw:lay(line,o)
    lay(edge,e);lay(fill,M)
    w,h=M.size;im=im.resize((round(w/S),round(h/S)),Image.LANCZOS)
    return im,pad/S
def stroke(pts,wid):
    x0=min(p[0]-w for p,w in zip(pts,wid));y0=min(p[1]-w for p,w in zip(pts,wid));x1=max(p[0]+w for p,w in zip(pts,wid));y1=max(p[1]+w for p,w in zip(pts,wid))
    return x0,y0,x1,y1
def ring(cx,cy,rx,ry,w,fill='#ff1a1a',edge='#ffffff',ew=6,turn=1.09,tilt=-2,**k):
    n=900;P=[];W=[]
    for i in range(n+1):
        t=i/n;a=math.radians(-118)-2*math.pi*turn*t;g=1+.055*(t-.5)       # 終わりが始まりの外を少し通り過ぎる
        x,y=rx*g*math.cos(a),ry*(g+.03*math.sin(3*a))*math.sin(a);c,s=math.cos(math.radians(tilt)),math.sin(math.radians(tilt))
        P.append((cx+x*c-y*s,cy+x*s+y*c));W.append(w/2*(.45+.55*min(1,t/.12))*(.35+.65*min(1,(1-t)/.10))*(1+.10*math.sin(2*a)))
    return paint(P,W,None,fill,edge,ew,**k)
def paint(P,W,head,fill,edge,ew,**k):
    x0,y0,x1,y1=stroke(P,W)
    if head:x0,y0,x1,y1=min([x0]+[p[0] for p in head]),min([y0]+[p[1] for p in head]),max([x1]+[p[0] for p in head]),max([y1]+[p[1] for p in head])
    m=Image.new('L',(int((x1-x0)*S)+2,int((y1-y0)*S)+2),0);d=ImageDraw.Draw(m)
    for (x,y),w in zip(P,W):
        X,Y,R=(x-x0)*S,(y-y0)*S,w*S;d.ellipse((X-R,Y-R,X+R,Y+R),fill=255)
    if head:
        q=[((x-x0)*S,(y-y0)*S) for x,y in head];d.polygon(q,fill=255)
    im,pad=finish(m,fill,edge,ew,**k);return im,x0-pad,y0-pad
def arrow(a,b,c,d_,w0,w1,hl,hw,fill='#ff1a1a',edge='#ffffff',ew=6,**k):
    B=lambda t:tuple((1-t)**3*p+3*(1-t)**2*t*q+3*(1-t)*t*t*r+t**3*s for p,q,r,s in zip(a,b,c,d_))
    dx,dy=d_[0]-c[0],d_[1]-c[1];L=math.hypot(dx,dy);ux,uy=dx/L,dy/L      # 頭は胴の先の向きにまっすぐ
    base=(d_[0]-ux*hl,d_[1]-uy*hl);n=600
    B2=lambda t:tuple((1-t)**3*p+3*(1-t)**2*t*q+3*(1-t)*t*t*r+t**3*s for p,q,r,s in zip(a,b,(c[0]-ux*hl,c[1]-uy*hl),(base[0]+ux*4,base[1]+uy*4)))
    P=[B2(i/n) for i in range(n+1)];W=[(w0+(w1-w0)*(i/n)**.9)/2 for i in range(n+1)]
    head=[d_,(base[0]-uy*hw/2,base[1]+ux*hw/2),(base[0]+uy*hw/2,base[1]-ux*hw/2)]
    return paint(P,W,head,fill,edge,ew,**k)
