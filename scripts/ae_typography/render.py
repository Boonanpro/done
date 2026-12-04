"""Render editable lettering from a trusted, room-local After Effects template."""
import hashlib
import json
import os
import subprocess
import sys
import tempfile
import time
import uuid
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))
from app.services import envato_shelf as shelf, timeline_draft as td, editor_workflows
from app.services.editor_media import import_media

REGISTRY = Path(os.environ.get('DAN_AE_TYPOGRAPHY') or Path.home() / '.dan/workspace/ae-typography')


def render(template, values, dest, *, layers=False, inspect=False):
    with shelf._slot(), tempfile.TemporaryDirectory(prefix='render-', dir=shelf.SHELF) as scratch:
        root = Path(scratch)
        event = root / 'event'
        subprocess.run(['swiftc', shelf.SCRIPTS / 'event.swift', '-o', event], check=True, capture_output=True, timeout=90)
        app = shelf.AE / 'Adobe After Effects 2027.app/Contents/MacOS/After Effects'
        worker = subprocess.Popen([app,'-m','-noui','-ApplePersistenceIgnoreState','YES','-NSQuitAlwaysKeepsWindows','NO'],
                                  stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, preexec_fn=shelf._low)
        def send(script, timeout=120):
            return subprocess.run([event,str(worker.pid),script],capture_output=True,timeout=timeout)
        try:
            ready=root/'ready'
            deadline=time.monotonic()+90
            while time.monotonic()<deadline and worker.poll() is None:
                send('var f=new File('+json.dumps(str(ready))+'); f.open("w");f.write(app.version);f.close();',30)
                if ready.exists():break
                time.sleep(.5)
            if not ready.exists():raise RuntimeError('After Effects を起動できません')
            job={**template,'values':values,'output':str(dest),'workingProject':str(root/'result.aep'),'report':str(root/'status')}
            script=root/'edit.jsx'
            entry = 'inspect.jsx' if inspect else 'layers.jsx' if layers else 'change.jsx'
            script.write_text('var DAN_TEXT_JOB='+json.dumps(job)+';\n'+Path(__file__).with_name('encode.jsx').read_text()+Path(__file__).with_name(entry).read_text())
            send('$.evalFile(new File('+json.dumps(str(script))+'))',300)
            status=root/'status'
            if not status.exists() or status.read_text()!='ok':
                raise RuntimeError(status.read_text() if status.exists() else '元の文字を読み込めません')
        finally:
            if worker.poll() is None:
                try:
                    send('app.beginSuppressDialogs();app.project.close(CloseOptions.DO_NOT_SAVE_CHANGES);app.quit();',8)
                    worker.wait(timeout=8)
                except subprocess.TimeoutExpired:
                    worker.terminate()
                    try: worker.wait(timeout=10)
                    except subprocess.TimeoutExpired:
                        worker.kill();worker.wait()
        if layers or inspect:
            return json.loads(dest.read_text(encoding='utf-8-sig'))
        if not template['still']:shelf._aerender(root/'result.aep',timeout=1800)
        if not dest.is_file() or dest.stat().st_size<256:raise RuntimeError('文字を描画できませんでした')


def import_project(room, source, name, composition, still, origin):
    """Import the AE source once. Rendered artwork and editable fields share a single library asset."""
    from scripts.ae_typography.text_scene import scene_from_layer

    source = Path(source).resolve()
    template = {'project': str(source), 'comp': composition or '', 'still': still}
    with tempfile.TemporaryDirectory() as scratch:
        folder = Path(scratch)
        config_dir = REGISTRY / str(uuid.UUID(room))
        config_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
        # AE Save As updates footage references for the snapshot's new location.
        # Keep it in that directory even while preparing a second import concurrently.
        with tempfile.NamedTemporaryFile(suffix='.aep', dir=config_dir, delete=False) as tmp:
            snapshot = Path(tmp.name)
        try:
            template.update(render({**template, 'snapshot': str(snapshot)}, [], folder / 'inspection.json', inspect=True))
            source_key = hashlib.sha256(snapshot.read_bytes()).hexdigest()
            archive = config_dir / (source_key + '.aep')
            os.replace(snapshot, archive)
        finally:
            snapshot.unlink(missing_ok=True)
        template['project'] = str(archive)
        fields = template['fields']
        values = [f['text'] for f in fields]
        encoded = json.dumps(template, ensure_ascii=False, sort_keys=True).encode()
        key = hashlib.sha256(encoded).hexdigest()
        pending = config_dir / (uuid.uuid4().hex + '.tmp')
        pending.write_bytes(encoded)
        os.replace(pending, config_dir / (key + '.json'))
        spec = {'template': key, 'values': values}
        if not still and all('at' in f and 'until' in f for f in fields):
            spec.update(starts=[f['at'] for f in fields], ends=[f['until'] for f in fields])
        metadata = {'ae_text': spec}
        if len(values) == 1:
            try:
                layer = render(template, values, folder / 'layer.json', layers=True)
                metadata['ae_scene'] = scene_from_layer(layer, values[0])
            except (RuntimeError, ValueError):
                pass  # retain the original composition and its editable source
        dest = folder / ('title.png' if still else 'title.mov')
        render(template, values, dest)
        return import_media(room, dest, name or template['comp'], origin=origin,
                            preserve_canvas=True, title_metadata=metadata)


def registered_template(room, key):
    if len(key) == 64 and all(c in '0123456789abcdef' for c in key):
        return json.loads((REGISTRY / room / (key + '.json')).read_bytes())
    return json.loads((REGISTRY / (room + '.json')).read_bytes())[key]


def update(request):
    from app.services import timeline_commands as tc
    from scripts.ae_typography.text_scene import scene_from_layer

    room = str(uuid.UUID(request['room']))
    content = str(uuid.UUID(request['content']))

    def selected(seq):
        _, track, clip = tc._find_clip(seq, request['clip'])
        if not clip or clip.get('asset_id') != request['asset'] or not clip.get('ae_text'):
            raise ValueError('このクリップが変わりました。選び直してください')
        if track.get('locked') or clip.get('locked'):
            raise ValueError('この段には鍵が掛かっています')
        return clip

    live = td._find_content(td._read_contents_raw(room), content)
    seq = live['timeline']['sequence']
    before = selected(seq)
    spec = before['ae_text']
    values = request['values']
    if len(values) != len(spec['values']) or not all(isinstance(v, str) and v.strip() for v in values):
        raise ValueError('各欄に文字を入力してください')
    if request.get('original', spec['values']) != spec['values']:
        raise ValueError('ほかの編集で文字が変わりました。選び直してください')
    legacy_layers = request.get('operation') == 'layers'
    if values == spec['values'] and not legacy_layers:
        return {'asset': before['asset_id']}

    recipe = before.get('envato') if spec['template'] == 'envato' else None
    scene = None
    next_spec = {**spec, 'values': values}
    with tempfile.TemporaryDirectory() as scratch:
        folder = Path(scratch)
        if recipe:
            item = next((i for i in shelf.catalog(include_removed=True) if i['id'] == recipe['component']), None)
            if not item:
                raise ValueError('元のテンプレートを読み込めません')
            labels = shelf.title_fields(item)
            if labels != spec['labels']:
                raise ValueError('元のテンプレートの文字欄が変わりました')
            supplied = {**recipe['values'], **dict(zip(labels, values))}
            assets = td._room_dir(room) / 'assets.json'
            inputs = shelf.resolve_values(item, supplied, {a['id']: a for a in json.loads(assets.read_bytes())})
            for field, value in zip(item['fields'], inputs):
                if field['type'] == 'number':
                    supplied[field['label']] = value
            size, color, outline = shelf.resolve_style(recipe.get('text_size'), recipe.get('text_color'), recipe.get('text_outline'))
            dest = shelf.render(item, inputs, td._room_dir(room) / 'envato-renders', font=recipe['font'],
                                text_scale=size, text_color=color, text_outline=outline)
        else:
            cfg = registered_template(room, spec['template'])
            if len(values) != len(cfg['fields']):
                raise ValueError('元のテンプレートの文字欄が変わりました')
            if legacy_layers or (request.get('operation') == 'edit' and len(values) == 1 and '\n' not in values[0]):
                try:
                    layer = render(cfg, values, folder / 'layer.json', layers=True)
                    scene = scene_from_layer(layer, values[0])
                except (RuntimeError, ValueError):
                    if legacy_layers:
                        raise
                if legacy_layers:
                    return {'scene': scene}
                if scene and not tc.can_place_title_scene(seq, before, scene):
                    scene = None
            if not scene:
                dest = folder / ('text.png' if cfg['still'] else 'text.mov')
                render(cfg, values, dest)
        if not scene:
            metadata = {'ae_text': next_spec}
            if recipe:
                metadata['envato'] = {**recipe, 'values': supplied}
            media = import_media(room, dest, values[0] + '（編集できる文字）', origin='editor',
                                 preserve_canvas=True, title_metadata=metadata)
            if not media.get('ok'):
                raise RuntimeError('文字の素材を保存できません')

    with td.content_edit_lock(room, content) as locked:
        if not locked:
            raise RuntimeError('編集中のため反映できません。もう一度お試しください')
        draft = td.create_draft(room, content)
        clip = selected(draft['sequence'])
        if clip != before or (scene and not tc.can_place_title_scene(draft['sequence'], clip, scene)):
            raise ValueError('描画中にクリップが変わりました。選び直してください')
        if scene:
            tc.set_title_scene(clip, scene)
        else:
            clip.update(asset_id=media['asset_id'], ae_text=next_spec, label=values[0])
            if recipe:
                clip['envato'] = {**recipe, 'values': supplied}
        result = editor_workflows.commit(draft, set(draft.get('baseline_problems') or []))
        if not result.get('ok'):
            raise ValueError('別の編集がありました。クリップを選び直してください')
    return {'asset': clip.get('asset_id')}


if __name__=='__main__':
    directory=Path(sys.argv[1])
    try:
        result={'ok':True,**update(json.loads((directory/'request.json').read_text()))}
    except Exception as exc:
        result={'ok':False,'error':str(exc)[:350]}
    tmp=directory/'result.tmp'
    tmp.write_text(json.dumps(result,ensure_ascii=False));os.replace(tmp,directory/'result.json')
