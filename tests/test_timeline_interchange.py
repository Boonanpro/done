from xml.etree import ElementTree as ET

from app.services import timeline_commands as commands
from app.services.timeline_xml import make_xml


def test_source_and_sequence_clocks_with_editable_titles():
    assets = {'a': {'kind': 'video', 'id': 'a', 'local_path': '/日本語/A & B.mov',
                    'proxy_path': '/proxy.mp4', 'metadata': {'fps': '24000/1001', 'audio_channels': 2, 'duration': 10}}}
    cut = {'id': 'c', 'asset_id': 'a', 'timeline_start': 1.5, 'timeline_end': 3, 'source_start': 2, 'source_end': 3.5}
    sequence = {'tracks': [{'type': 'video', 'clips': [cut]}], 'frame_rate': 30}
    motion = {'animation': 'pop', 'animationSpeed': 1.5, 'gradient': ['#000000', '#ffffff']}
    caption = commands.add_caption(sequence, text='初稿', timeline_start=0, timeline_end=.4, style=motion)
    commands.set_clip(sequence, clip_id=caption['clip_id'], text='編集 <A&B>')
    assert sequence['tracks'][1]['clips'][0]['style'] == motion
    xml = ET.fromstring(make_xml(sequence, assets, '原本')['xml'])
    video = xml.find('.//sequence/media/video/track/clipitem')
    assert [int(video.findtext(k)) for k in ('start', 'end', 'in', 'out')] == [45, 90, 60, 105]
    assert video.findtext('rate/timebase') == '30'
    assert video.findtext('file/rate/timebase') == '24' and video.findtext('file/rate/ntsc') == 'TRUE'
    assert video.findtext('file/pathurl').endswith('/A%20%26%20B.mov')
    assert [a.text for a in xml.findall('./sequence/media/audio/track/clipitem/sourcetrack/trackindex')] == ['1', '2']
    assert xml.findtext(".//generatoritem/effect/parameter[parameterid='str']/value") == '編集 <A&B>'


def test_editing_converted_title_preserves_scene_and_export_in_legacy_project():
    scene = {'html': '<svg></svg>', 'ae_title': {'key': 'title', 'text': '初稿', 'font': 'Test', 'size': 100},
             'params': {'edits': {'title': {'scale': 1.5}}}}
    clip = {'id': 's', 'scene': scene, 'timeline_start': 0, 'timeline_end': 1/30}
    seq = {'tracks': [{'type': 'video', 'clips': [clip]}]}
    assert commands.set_clip(seq, clip_id='s', text='変更後')['ok']
    assert scene['html'] == '<svg></svg>'
    assert scene['params']['edits']['title'] == {'text': '変更後', 'scale': 1.5}
    result = make_xml(seq, {}, 'テスト')
    item = ET.fromstring(result['xml']).find('.//generatoritem')
    assert item.findtext('end') == '1'
    assert item.findtext("effect/parameter[parameterid='str']/value") == '変更後'
    assert item.findtext("effect/parameter[parameterid='fontsize']/value") == '150'
