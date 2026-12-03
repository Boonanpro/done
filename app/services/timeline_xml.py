"""Final Cut Pro 7 interchange XML for an editable cut in Premiere or Resolve."""
from __future__ import annotations

import re
from collections import defaultdict
from fractions import Fraction
from functools import lru_cache
from pathlib import Path, PurePosixPath, PureWindowsPath
from xml.etree import ElementTree as ET

from app.services.lane_switches import clip_lanes, lane_key, switched_off


def child(parent, tag, value=None, **attributes):
    node = ET.SubElement(parent, tag, attributes)
    if value is not None:
        # XML 1.0 cannot represent these control characters (including in clip names).
        node.text = re.sub(r'[\x00-\x08\x0b\x0c\x0e-\x1f\ud800-\udfff\ufffe\uffff]', '', str(value))
    return node


def rate(parent, fps):
    node = child(parent, 'rate')
    child(node, 'timebase', round(fps))
    child(node, 'ntsc', 'TRUE' if abs(fps - round(fps)) > .001 else 'FALSE')


def source_rate(asset, default):
    meta = asset.get('metadata') or {}
    video = next((s for s in meta.get('streams') or [] if s.get('codec_type') == 'video'), {})
    value = meta.get('fps') or video.get('avg_frame_rate') or video.get('r_frame_rate')
    try:
        fps = float(Fraction(str(value)))
    except (ValueError, ZeroDivisionError, OverflowError):
        return default
    if not 1 <= fps <= 240:
        return default
    base = round(fps)
    return base * 1000 / 1001 if abs(fps - base * 1000 / 1001) < .002 else base


@lru_cache(maxsize=2048)
def _original_clock(path, size, modified_ns):
    # Older editor imports kept dimensions and duration without the source frame rate/timecode.
    # Key by the actual media file so replacing it cannot reuse stale values.
    from app.api.production_asset_routes import _probe_video
    return _probe_video(Path(path))


def original_location(asset):
    for name in ('local_path', 'original_uri'):
        path = str(asset.get(name) or '')
        for cls in (PurePosixPath, PureWindowsPath):
            candidate = cls(path)
            if candidate.is_absolute():
                return candidate.name, candidate.as_uri()
    return asset.get('filename') or asset['id'], None


def parameter(effect, ident, label, value):
    p = child(effect, 'parameter')
    child(p, 'parameterid', ident)
    child(p, 'name', label)
    if isinstance(value, dict):
        v = child(p, 'value')
        for k, number in value.items():
            child(v, k, number)
    else:
        child(p, 'value', value)
    return p


def effect(parent, name, ident, kind, media):
    e = child(parent, 'effect')
    child(e, 'name', name)
    child(e, 'effectid', ident)
    child(e, 'effecttype', kind)
    child(e, 'mediatype', media)
    return e


def make_xml(sequence, assets, title):
    # Share the editor's frame boundaries, canvas and audio inheritance rules with the MP4 export.
    from app.api import production_asset_routes as render

    fps = render._sequence_frame_rate(sequence)
    width, height = render._native_export_canvas(sequence.get('format'))
    tracks = sequence.get('tracks') or []
    lanes = clip_lanes(tracks)
    disabled = switched_off(sequence)
    xml = ET.Element('xmeml', version='5')
    seq = child(xml, 'sequence', id='sequence-1')
    child(seq, 'name', title)
    duration = max([float(sequence.get('duration') or 0)] +
                   [float(c['timeline_end']) for t in tracks for c in t.get('clips', [])])
    child(seq, 'duration', render._frame_index(duration, fps))
    rate(seq, fps)
    tc = child(seq, 'timecode')
    rate(tc, fps)
    child(tc, 'frame', 0)
    child(tc, 'string', '00:00:00:00')
    child(tc, 'displayformat', 'NDF')
    media = child(seq, 'media')
    video = child(media, 'video')
    fmt = child(child(video, 'format'), 'samplecharacteristics')
    rate(fmt, fps)
    child(fmt, 'width', width)
    child(fmt, 'height', height)
    child(fmt, 'pixelaspectratio', 'square')
    child(fmt, 'fielddominance', 'none')
    audio = child(media, 'audio')
    rows = {'video': defaultdict(list), 'audio': defaultdict(list)}
    files = {}
    links = defaultdict(list)
    issues = set()
    entries = 0

    def note(clip, start, end, reason):
        issues.add(reason)
        m = child(seq, 'marker')
        child(m, 'name', clip.get('label') or clip.get('text') or clip['id'])
        child(m, 'comment', reason)
        child(m, 'in', start)
        child(m, 'out', end)

    metadata = {}
    def source_metadata(asset):
        if not asset:
            return {}
        aid = asset['id']
        if aid not in metadata:
            meta = asset.get('metadata') or {}
            path = asset.get('local_path')
            if asset.get('kind') == 'video' and path and ('timecode' not in meta or not meta.get('fps')):
                try:
                    stat = Path(path).stat()
                    probed = _original_clock(path, stat.st_size, stat.st_mtime_ns)
                    if 'probe_error' not in probed:
                        meta = {**meta, **{k: v for k, v in probed.items() if v is not None}}
                except OSError:
                    pass  # Offline sources keep their registered data and can be relinked in the NLE.
            metadata[aid] = meta
        return metadata[aid]

    audio_info = {}
    def channels(asset):
        aid = asset.get('id')
        if aid not in audio_info:
            meta = source_metadata(asset)
            streams = [s for s in meta.get('streams') or [] if s.get('codec_type') == 'audio']
            n = meta.get('audio_channels') or (streams[0].get('channels') if streams else None)
            if meta.get('has_audio') is False or ('audio_codec' in meta and not meta['audio_codec']) or asset.get('kind') == 'image':
                n = 0
            elif n is None:
                n = render._audio_channels(asset.get('local_path'))
            audio_info[aid] = max(0, min(32, int(n)))
        return audio_info[aid]

    def add(clip, category, lane, enabled=True, link=None, channel=1):
        nonlocal entries
        start, end = (render._frame_index(float(clip[k]), fps) for k in ('timeline_start', 'timeline_end'))
        if end <= start:
            return
        entries += 1
        aid = clip.get('asset_id')
        asset = assets.get(aid)
        scene = clip.get('scene') or {}
        title_info = scene.get('ae_title') or {}
        if title_info and not aid:
            edit = ((scene.get('params') or {}).get('edits') or {}).get(title_info['key']) or {}
            clip = {**clip, 'text':edit.get('text', title_info['text']), 'scene':None}
            issues.add('AE文字レイヤーは編集できる基本タイトル。装飾・動きは編集ソフトで確認')
        caption = not aid and isinstance(clip.get('text'), str) and not clip.get('scene')
        if not asset and not caption:
            note(clip, start, end, '素材・場面・領域効果は元の作品を参照')
            return
        ident = f'item-{entries}'
        item = ET.Element('generatoritem' if caption else 'clipitem', id=ident)
        rows[category][(lane, channel)].append((start, item))
        meta = source_metadata(asset)
        src_fps = fps if caption or asset['kind'] != 'video' else source_rate({'metadata':meta}, fps)
        length = (end - start) / fps
        src = max(0, float(clip.get('source_start') or 0))
        speed = render._clip_speed(clip)
        is_still = bool(asset and asset.get('kind') == 'image')
        freeze = False
        if asset and asset['kind'] == 'video':
            src, _, _, source_duration, freeze = render._clip_source_range(clip, meta)
            if not freeze and length * speed - source_duration > .5 / fps:
                note(clip, start, end, '末尾のフレームを延長した区間は元の作品を参照')
        # Clip items use the sequence clock (even when their file has a different native rate).
        src_in = render._frame_index(src, fps)
        src_out = src_in + max(1, round(length * fps * speed))
        file_duration = max(src_out, round(float(meta.get('duration') or 0) * fps))
        filename, uri = original_location(asset) if asset else ('', None)
        child(item, 'name', clip.get('text') if caption else clip.get('label') or filename)
        child(item, 'duration', file_duration)
        rate(item, fps)
        child(item, 'start', start)
        child(item, 'end', end)
        child(item, 'in', src_in)
        child(item, 'out', src_out)
        child(item, 'enabled', 'TRUE' if enabled else 'FALSE')
        if caption:
            style = clip.get('style') or {}
            gen = effect(item, 'Text', 'Text', 'generator', 'video')
            child(gen, 'effectcategory', 'Text')
            parameter(gen, 'str', 'Text', clip['text'].replace('\n', '\r'))
            if title_info:
                parameter(gen, 'fontname', 'Font', edit.get('font') or title_info['font'])
            size = title_info['size'] * float(edit.get('scale') or 1) if title_info else height * .052 * float(style.get('fontSize') or 1)
            parameter(gen, 'fontsize', 'Size', round(size))
            parameter(gen, 'fontalign', 'Alignment', {'left':1, 'right':3}.get(style.get('textAlign'), 2))
            parameter(gen, 'origin', 'Origin', {'horiz':style.get('x', 0), 'vert':.5-float(style.get('y', .08))})
            if style or clip.get('transform_keys'):
                issues.add('字幕は編集できる基本タイトル。書体・装飾・動きは編集ソフトで確認')
            return
        if is_still:
            child(item, 'stillframe', 'TRUE')
        if aid not in files:
            files[aid] = f'file-{len(files)+1}'
            f = child(item, 'file', id=files[aid])
            child(f, 'name', filename)
            if uri:
                child(f, 'pathurl', uri)
            else:
                issues.add('元素材をファイル名で再リンク')
            rate(f, src_fps)
            if meta.get('duration'):
                child(f, 'duration', round(float(meta['duration']) * src_fps))
            timecode = child(f, 'timecode')
            rate(timecode, src_fps)
            child(timecode, 'string', meta.get('timecode') or '00:00:00:00')
            child(timecode, 'displayformat', 'DF' if ';' in str(meta.get('timecode')) else 'NDF')
            fm = child(f, 'media')
            if asset['kind'] != 'audio':
                dims = child(child(fm, 'video'), 'samplecharacteristics')
                for key in ('width', 'height'):
                    if meta.get(key):
                        child(dims, key, meta[key])
            if channels(asset):
                child(child(fm, 'audio'), 'channelcount', channels(asset))
        else:
            child(item, 'file', id=files[aid])
        stream = child(item, 'sourcetrack')
        child(stream, 'mediatype', category)
        if category == 'audio':
            child(stream, 'trackindex', channel)
            gain = clip.get('volume')
            if gain is not None and float(gain) != 1:
                level = effect(child(item, 'filter'), 'Audio Levels', 'audiolevels', 'audiolevels', 'audio')
                parameter(level, 'level', 'Level', gain)
        if link:
            links[link].append((item, category))
        if freeze or speed != 1:
            fx = effect(child(item, 'filter'), 'Time Remap', 'timeremap', 'motion', category)
            parameter(fx, 'speed', 'speed', 0 if freeze else speed * 100)
            note(clip, start, end, '速度変更・静止フレームは読み込み後に確認')
        if category == 'video' and any(clip.get(k) for k in ('crop', 'position', 'transform', 'motion_keys', 'transform_keys', 'effects', 'grade', 'blend', 'region', 'shape', 'opacity_keys')):
            note(clip, start, end, '位置・拡大・合成効果は元の作品を参照')

    # Use separate audio tracks for each source channel so stereo recordings keep both channels.
    explicit_audio = any(t.get('type') == 'audio' and t.get('clips') for t in tracks)
    audible = {c['id'] for c in render._sequence_audio_clips(sequence)}
    base, _ = render._sequence_z_items(sequence)
    implicit = {c['id'] for c in base} if not explicit_audio else set()
    for track in tracks:
        for clip in track.get('clips') or []:
            zone, lane = lanes[str(clip['id'])]
            off = lane_key(zone, lane) in disabled
            asset = assets.get(clip.get('asset_id')) or {}
            group = clip.get('link_id') or (clip['id'] if clip['id'] in implicit else None)
            if zone == 'visual':
                add(clip, 'video', lane, not off and not track.get('hidden') and render._clip_video_enabled(clip), group)
                if clip['id'] not in implicit or asset.get('kind') != 'video':
                    continue
            if not asset:
                continue
            sound = not off and not clip.get('muted') and (zone == 'visual' or clip['id'] in audible)
            if zone == 'visual' and render._clip_source_range(clip, asset.get('metadata') or {})[-1]:
                sound = False
            for ch in range(1, channels(asset)+1):
                add(clip, 'audio', lane, sound, group, ch)

    indices = {}
    for kind, parent in [('video', video), ('audio', audio)]:
        for track_index, (_, clips) in enumerate(sorted(rows[kind].items()), 1):
            tr = child(parent, 'track')
            for clip_index, (_, item) in enumerate(sorted(clips, key=lambda row: row[0]), 1):
                tr.append(item)
                indices[item] = track_index, clip_index
    for group in links.values():
        if len(group) < 2:
            continue
        for item, _ in group:
            for member, kind in group:
                link = child(item, 'link')
                child(link, 'linkclipref', member.get('id'))
                child(link, 'mediatype', kind)
                ti, ci = indices[member]
                child(link, 'trackindex', ti)
                child(link, 'clipindex', ci)
    ET.indent(xml)
    body = ET.tostring(xml, encoding='unicode').replace('\r', '&#13;')
    return {'xml':'<?xml version="1.0" encoding="UTF-8"?>\n<!DOCTYPE xmeml>\n' + body,
            'notes':sorted(issues)}
