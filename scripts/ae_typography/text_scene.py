"""Build an editable scene from point text and sampled After Effects 2D transforms."""
import json
from xml.etree import ElementTree as ET

from PIL import ImageFont

from app.services.scene_fonts import font_path, registry


def scene_from_layer(layer, text):
    def color(rgb):
        return 'none' if rgb is None else '#' + ''.join(f'{round(max(0, min(1, v)) * 255):02x}' for v in rgb[:3])

    size = float(layer['size'])
    width, height = int(layer['width']), int(layer['height'])
    # Serve the same face to the editor and the renderer. Missing fonts are reported before
    # touching the clip, rather than silently substituting a different design on another device.
    aliases = {'SourceHanSerif-Heavy':'SourceHanSerifJP-Heavy', 'HiraKakuProN-W6':'HiraginoW6',
               'HiraKakuProN-W8':'HiraginoW8', 'ToppanBunkyuMidashiMincho-ExtraBold':'ToppanMidashiMincho'}
    family = aliases.get(layer['font'], layer['font'])
    fonts = registry()
    match = next((f for f in fonts if family in (f['family'], f['file'].rsplit('.', 1)[0])), None)
    if not match:
        raise ValueError(f"エディターで使える書体に {layer['font']} がありません。元のデザインで文字を編集できます。")
    family = match['family']
    # AE's Japanese proportional spacing can differ from the browser's OpenType layout.
    # Measure the template once so a replacement string keeps the original horizontal scale.
    face = ImageFont.truetype(str(font_path(match['file'])), round(size))
    reference = layer['referenceText']
    ink = face.getmask(reference).getbbox()
    browser_width = (ink[2] - ink[0]) * size / round(size) + float(layer['spacing']) * size * max(0, len(reference)-1) if ink else 0
    x_correction = layer['referenceWidth'] / browser_width if browser_width > 0 else 1
    weight = '900' if any(w in str(layer.get('face')).lower() for w in ('heavy', 'black')) else (
        '700' if 'bold' in str(layer.get('face')).lower() else '400')
    italic = 'italic' if 'italic' in str(layer.get('face')).lower() else 'normal'
    # The SVG text origin is the AE point-text baseline. Anchor, rotation and non-uniform
    # scale belong to the enclosing group, so editing a word leaves its animation intact.
    svg = ET.Element('svg', {'width': str(width), 'height': str(height), 'viewBox': f'0 0 {width} {height}'})
    group = ET.SubElement(svg, 'g', id='pose')
    letters = ET.SubElement(group, 'text', {
        'data-edit': 'title', 'data-label': 'テロップ', 'font-family': family, 'font-size': str(size),
        'text-anchor': layer['align'], 'font-weight': weight, 'font-style': italic,
        'letter-spacing': f"{float(layer['spacing'])*size}px", 'fill': color(layer['fill']),
        'stroke': color(layer['stroke']), 'stroke-width': str(layer['strokeWidth']),
        'paint-order': 'normal' if layer['strokeOverFill'] else 'stroke fill',
        'style': 'white-space:pre',
    })
    letters.text = text
    look = layer.get('look')
    if look:
        defs = ET.SubElement(svg, 'defs')
        glyph = ET.SubElement(defs, 'g', id='glyph')
        group.remove(letters)
        glyph.append(letters)
        # The use elements share one editable text node. Changing its wording updates every pass.
        for name in ('fill', 'stroke', 'stroke-width'):
            letters.attrib.pop(name, None)
        ramp = ET.SubElement(defs, 'linearGradient', id='face', x1='0%', x2='0%', y1='0%', y2='100%')
        for offset, rgb in ((look['stop'],look['colors'][0]), (1,look['colors'][1])):
            ET.SubElement(ramp, 'stop', {'offset': str(offset), 'stop-color':color(rgb)})
        bounds = {'x':'-80%', 'y':'-150%', 'width':'260%', 'height':'400%'}
        glow = ET.SubElement(defs,'filter', id='glow', **bounds)
        ET.SubElement(glow,'feGaussianBlur', stdDeviation=str(look['blur']/2))
        shadow = ET.SubElement(defs,'filter', id='shadow', **bounds)
        ET.SubElement(shadow,'feDropShadow', {'dx':str(look['dx']), 'dy':str(look['dy']),
            'stdDeviation':str(look['softness']/2), 'flood-color':color(look['shadow']),
            'flood-opacity':str(look['shadowOpacity'])})
        for fill, stroke, sw, filt, alpha in (
            (color(look['glow']),color(look['glow']),look['glowWidth'],'url(#glow)',look['glowOpacity']),
            (color(look['border']),color(look['border']),look['borderWidth'],'url(#shadow)',1),
            ('url(#face)','none',0,'none',1)):
            ET.SubElement(group, 'use', {'href':'#glyph','fill':fill,'stroke':stroke,'stroke-width':str(sw),
                'stroke-linejoin':'round','filter':filt,'opacity':str(alpha)})
    frames = [[round(float(v), 5) for v in row] for row in layer['frames']]
    if all(row == frames[0] for row in frames):
        frames = frames[:1]
    js = """
const g = document.querySelector('#pose'), frames = FRAMES;
const state = { f: 0 };
const color = window.danParams?.edits?.title?.color;
if (color) (g.querySelector('use:last-child') || g.querySelector('text')).setAttribute('fill',color);
function draw() {
  const [x,y,ax,ay,sx,sy,rotation,alpha] = frames[Math.min(frames.length-1,Math.floor(state.f+0.00001))];
  g.setAttribute('transform','translate('+x+' '+y+') rotate('+rotation+') scale('+(sx*XCORRECTION)+' '+sy+') translate('+(-ax)+' '+(-ay)+')');
  g.setAttribute('opacity',alpha);
}
draw();
const timeline = gsap.timeline({paused:true}).to(state,{f:COUNT,duration:DURATION,ease:'none',onUpdate:draw},0);
window.__timelines = {title:timeline};"""
    js = js.replace('XCORRECTION', str(round(x_correction, 6))).replace('FRAMES', json.dumps(frames, separators=(',', ':'))).replace('COUNT', str(layer['duration'] * layer['fps'])).replace('DURATION', str(layer['duration']))
    return {'width':width, 'height':height, 'duration':layer['duration'],
            'ae_title': {'text':text, 'key':'title', 'font':family, 'size':size},
            'html': ET.tostring(svg, encoding='unicode') + '<script>' + js + '</script>'}
