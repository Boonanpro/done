"""Place pictures and captions on reusable display lanes, preserving compositing order."""
import math
from collections import defaultdict

from app.services import timeline_authors
from app.services.lane_switches import clip_lanes, lane_key


def _items(seq):
    tracks = seq.get('tracks', [])
    lanes = clip_lanes(tracks)
    return [(lanes[str(c['id'])][1], c, t) for t in tracks if t.get('type') != 'audio'
            for c in t.get('clips', []) if c.get('id')]


def _overlaps(c, start, end):
    return c['timeline_start'] < end and start < c['timeline_end']


def _floor(clip, track):
    return 2 if clip.get('track') == 'caption' or track.get('type') == 'caption' else 1


def assign_added(seq, clip_id, *, front):
    items = _items(seq)
    layer, clip, track = next(row for row in items if row[1]['id'] == clip_id)
    a, b = clip['timeline_start'], clip['timeline_end']
    simultaneous = [(z, c) for z, c, _ in items if c is not clip and _overlaps(c, a, b)]
    # Keep an automatically placed picture below existing captions if the allocator
    # chose that order. An explicit foreground request must clear every active item.
    behind = [z for z, _ in simultaneous if front or z <= layer]
    minimum = max(_floor(clip, track), math.floor(max(behind, default=-1)) + 1)
    above = [z for z, _ in simultaneous if not front and z > layer]
    if above and minimum >= min(above):
        return
    while any(seq.get('lane_switches', {}).get(lane_key('visual', minimum), {}).values()):
        minimum += 1
        if above and minimum >= min(above):
            return
    clip['layer'] = minimum


def _neighbors(rows):
    """Only overlapping clips constrain each other. Keep long timelines sparse."""
    neighbors = [[] for _ in rows]
    active = []
    for i in sorted(range(len(rows)), key=lambda n: rows[n][1]['timeline_start']):
        c = rows[i][1]
        start = c['timeline_start']
        active = [j for j in active if rows[j][1]['timeline_end'] > start]
        for j in active:
            neighbors[i].append(j)
            neighbors[j].append(i)
        active.append(i)
    return neighbors


def _visual(rows, movable, reserved):
    # Stable tie order agrees with the picture/scene/caption compositor.
    rows.sort(key=lambda r: (r[0], 2 if _floor(r[1], r[2]) == 2 else int(isinstance(r[1].get('scene'), dict))))
    neighbors = _neighbors(rows)
    # An immovable foreground clip bounds all clips below it, including indirect
    # overlaps. Retain an original fraction only where no integer fits that bound.
    ceilings = [math.inf] * len(rows)
    for i in reversed(range(len(rows))):
        original, clip, _ = rows[i]
        if clip['id'] not in movable or original == 0:
            ceilings[i] = original
        if math.isfinite(ceilings[i]):
            limit = math.ceil(ceilings[i]) - 1
            while limit in reserved:
                limit -= 1
            for j in neighbors[i]:
                if j < i:
                    ceilings[j] = min(ceilings[j], max(rows[j][0], limit))
    chosen = []
    for i, (original, clip, track) in enumerate(rows):
        layer = original
        if clip['id'] in movable and original != 0:
            below = max((chosen[j] for j in neighbors[i] if j < i), default=-1)
            layer = max(_floor(clip, track), math.floor(below) + 1)
            while layer in reserved:
                layer += 1
            layer = min(layer, ceilings[i])
        chosen.append(layer)
    return chosen


def _audio(rows, movable, reserved):
    def music(c):
        return c.get('role') in ('bgm', 'music')

    used = defaultdict(list)
    chosen = [z for z, _, _ in rows]
    for z, c, _ in rows:
        if c['id'] not in movable:
            used[z].append(c)
    top = 0
    for i in sorted(range(len(rows)), key=lambda j: (music(rows[j][1]), rows[j][1]['timeline_start'])):
        original, c, _ = rows[i]
        layer = original
        if c['id'] in movable:
            if music(c):
                layer = math.floor(top) + 1
            else:
                layer = 0 if original == 0 or c.get('role') in ('voice', 'dialogue') else 1
            while layer in reserved or any(_overlaps(other, c['timeline_start'], c['timeline_end'])
                                            for other in used[layer]):
                layer += 1
            used[layer].append(c)
        if not music(c):
            top = max(top, layer)
        chosen[i] = layer
    return chosen


def compact(seq, *, eligible=None, previous=None):
    """Pack Dan's display lanes. Storage tracks, timing and clip content stay intact."""
    tracks = seq.get('tracks', [])
    lanes = clip_lanes(tracks)
    old_lanes = clip_lanes(previous.get('tracks', [])) if previous else {}
    by_zone = defaultdict(list)
    old_positions = timeline_authors.placements(previous)
    positions = timeline_authors.placements(seq)
    reserved = defaultdict(set)
    for key, flags in (seq.get('lane_switches') or {}).items():
        zone, _, value = key.partition('-')
        if any((flags or {}).values()):
            try:
                reserved[zone].add(float(value))
            except ValueError:
                continue
    movable = set()
    for t in tracks:
        for c in t.get('clips', []):
            cid = c.get('id')
            if str(cid) not in lanes:
                continue
            zone, z = lanes[str(cid)]
            old_zone, old_z = old_lanes.get(str(cid), (zone, z))
            same_placement = old_zone == zone and old_positions.get(str(cid)) == positions[str(cid)]
            protected = (c.get('approved') or c.get('locked') or c.get('hidden') or
                         t.get('locked') or t.get('hidden') or t.get('muted'))
            if protected or (eligible is not None and cid not in eligible) or (
                    old_z in reserved[zone] and (str(cid) in old_positions or previous is None)):
                if same_placement:
                    z = old_z
            else:
                movable.add(cid)
            by_zone[zone].append((z, c, t))
    layers = {}
    intended = {}
    originals = {}
    moved = 0
    for zone, plan in [('visual', _visual), ('audio', _audio)]:
        rows = by_zone[zone]
        chosen = plan(rows, movable, reserved[zone])
        layers[zone] = len(set(chosen))
        for (original, c, _), layer in zip(rows, chosen):
            intended[str(c['id'])] = (zone, layer)
            if c['id'] in movable:
                originals[str(c['id'])] = (c, 'layer' in c, c.get('layer'))
                # An explicit value keeps the implicit allocator from assigning a
                # different row on the next save (notably when adding sound effects).
                c['layer'] = layer
                moved += int(layer != original)
    # Legacy implicit rows depend on *all* requested levels. For example, inserting an
    # integer between two old levels may shift a locked fractional row. Keep that
    # zone's original assignment if the editor cannot display the planned positions.
    actual = clip_lanes(tracks)
    failed = {zone for cid, (zone, z) in intended.items() if actual[cid] != (zone, z)}
    if failed:
        for cid, (c, had_layer, old_layer) in originals.items():
            if intended[cid][0] in failed:
                if had_layer:
                    c['layer'] = old_layer
                else:
                    c.pop('layer', None)
        actual = clip_lanes(tracks)
        moved = sum(actual[cid] != lanes[cid] for cid in lanes)
        for zone in failed:
            layers[zone] = len({z for kind, z in actual.values() if kind == zone})
        if any(cid not in originals and actual[cid] != target for cid, target in intended.items()):
            return {'ok': False, 'error': '手で置いたクリップや固定した段が動くため、この配置は保存できません。'}
    return {'ok': True, 'moved': moved, 'layers': layers['visual'], 'audio_layers': layers['audio']}


def compact_draft(draft, previous):
    seq = draft['sequence']
    old = timeline_authors.placements(previous)
    authors = timeline_authors.last_by(draft['room_id'], draft['content_id'])
    scope = draft.get('edit_scope')
    eligible = timeline_authors.automatic_placements(old, seq, authors)
    if scope is not None:
        eligible.difference_update(old.keys() - set(scope['clip_ids']))
    # Scope validation also protects the time occupied by a locked/approved clip.
    protected = [c for t in previous.get('tracks', []) for c in t.get('clips', [])
                 if t.get('locked') or c.get('approved') or c.get('locked')]
    if protected:
        eligible.difference_update(c['id'] for t in seq.get('tracks', []) for c in t.get('clips', [])
                                   if any(_overlaps(p, c['timeline_start'], c['timeline_end']) for p in protected))
    return compact(seq, eligible=eligible, previous=previous)
