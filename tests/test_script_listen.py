"""The script listening screen's text handling (app/services/script_listen.py)."""
import numpy as np

import pytest
from app.services import script_listen as S


def _para(runs, start=1, style='NORMAL_TEXT'):
    els, idx = [], start
    for text, ts, extra in runs:
        els.append({'startIndex': idx, 'textRun': {'content': text, 'textStyle': ts, **extra}})
        idx += sum(S._units16(c) for c in text)
    return {'paragraph': {'elements': els, 'paragraphStyle': {'namedStyleType': style}}, 'startIndex': start}


def _doc(*paras):
    content, idx = [], 1
    for p in paras:
        runs = p if isinstance(p, list) else [(p, {}, {})]
        style = 'NORMAL_TEXT'
        if isinstance(p, tuple): runs, style = [(p[0], {}, {})], p[1]
        el = _para(runs, idx, style)
        content.append(el)
        idx += sum(S._units16(c) for r in runs for c in r[0])
    return {'body': {'content': content}}


BLUE = {'foregroundColor': {'color': {'rgbColor': {'red': 0.07, 'green': 0.33, 'blue': 0.8}}}}


def test_only_script_sentences_are_spoken():
    doc = _doc(('台本 第1稿\n', 'HEADING_1'), ('◎サムネ\n', 'HEADING_2'), 'A（本命）\n', ('◎タイトル\n', 'HEADING_2'),
               '今までありがとう。\n', ('◎前提と狙い\n', 'HEADING_2'), '狙い：登録してもらう。\n', ('◎台本\n', 'HEADING_2'),
               ('【1】はじめに\n', 'HEADING_2'), ('▼お礼\n', 'HEADING_3'), [('［笑顔で］\n', BLUE, {})],
               '中村です。今日は「大事なお知らせ。本当です。」があります！？\n', '次の段落です。\n')
    units = S.outline(doc)
    says = [u for u in units if u['kind'] == 'say']
    assert [u['speak'] for u in says] == ['中村です。', '今日は「大事なお知らせ。本当です。」があります！？', '次の段落です。']
    # 11/19: one short pause everywhere, no longer stops at paragraphs and sections
    assert [u['gap'] for u in says] == ['s', 's', 's']
    notes = [u['text'] for u in units if u['kind'] == 'note']
    assert 'A（本命）' in notes and '［笑顔で］' in notes and '狙い：登録してもらう。' in notes


def test_blue_notes_inside_a_sentence_are_not_spoken_but_kept_for_editing():
    doc = _doc(('◎台本\n', 'HEADING_2'), [('ここで', {}, {}), ('［画面を出す］', BLUE, {}), ('話します。\n', {}, {})])
    say = [u for u in S.outline(doc) if u['kind'] == 'say'][0]
    assert say['speak'] == 'ここで話します。'
    assert say['text'] == 'ここで［画面を出す］話します。'


def test_suggested_text_is_read_as_accepted_and_locked():
    doc = _doc(('◎台本\n', 'HEADING_2'),
               [('古い', {}, {'suggestedDeletionIds': ['x']}), ('新しい', {}, {'suggestedInsertionIds': ['y']}), ('文です。\n', {}, {})])
    say = [u for u in S.outline(doc) if u['kind'] == 'say'][0]
    assert say['speak'] == '新しい文です。' and say['locked']


def test_edit_touches_only_the_changed_characters():
    old, new = '本当に驚きました。', '本当にびっくりしました。'
    reqs = S.edit_requests(100, old, new)
    doc = list(old)
    for r in reqs:   # apply like the Docs API would, positions are doc indices (start at 100)
        if 'deleteContentRange' in r:
            a, b = r['deleteContentRange']['range']['startIndex'] - 100, r['deleteContentRange']['range']['endIndex'] - 100
            del doc[a:b]
        else:
            i = r['insertText']['location']['index'] - 100
            doc[i:i] = list(r['insertText']['text'])
    assert ''.join(doc) == new
    assert all(r.get('deleteContentRange', {}).get('range', {}).get('startIndex', 103) >= 103 for r in reqs)


def test_edit_positions_count_utf16():
    reqs = S.edit_requests(10, '😀あ', '😀い')
    assert reqs[0]['deleteContentRange']['range'] == {'startIndex': 12, 'endIndex': 13}


def test_trim_cuts_head_and_tail_silence():
    rate = 1000
    x = np.concatenate([np.zeros(500), np.full(300, 8000), np.zeros(700)]).astype('int16')
    y = S._trim(x, rate)
    assert 300 <= len(y) <= 300 + 2 * 30 + 20


def test_new_text_takes_the_boldness_of_what_it_replaces():
    old, new = '強く言います。', '強く言わせてください。'
    reqs = S.edit_requests(1, old, new, '1100000')
    styles = [r['updateTextStyle'] for r in reqs if 'updateTextStyle' in r]
    assert styles and all(st['textStyle']['bold'] is False for st in styles)


def test_a_star_heading_inside_the_script_stays_in_the_script():
    doc = _doc(('◎前提と狙い\n', 'HEADING_2'), '狙い：予約。\n', ('◎台本\n', 'HEADING_2'), ('▼追加特典\n', 'HEADING_3'),
               '振り切りました。\n', ('◎追加特典①ブーストセット\n', 'HEADING_3'), '1つ目はこれです。\n')
    units = S.outline(doc)
    star = next(u for u in units if u['text'].startswith('◎追加特典'))
    assert star['level'] == 3 and star['read']
    said = [u for u in units if u['kind'] == 'say']
    assert [u['speak'] for u in said] == ['振り切りました。', '1つ目はこれです。']
    assert said[1]['section'].startswith('◎追加特典') and said[0]['gap'] == 's'


def test_suggestions_show_where_they_are_and_are_listed_once():
    doc = _doc(('◎台本\n', 'HEADING_2'),
               [('古い', {}, {'suggestedDeletionIds': ['x']}), ('新しい', {}, {'suggestedInsertionIds': ['x']}), ('文です。', {}, {}),
                ('消える文です。', {}, {'suggestedDeletionIds': ['y']}), ('残る文です。\n', {}, {})],
               [('全部消える段落です。\n', {}, {'suggestedDeletionIds': ['z']})])
    units = S.outline(doc)
    for n, u in enumerate(units): u['n'] = n
    says = [u for u in units if u['kind'] == 'say']
    assert [u['speak'] for u in says] == ['新しい文です。', '残る文です。']
    assert says[0]['segs'][:2] == [{'t': '古い', 'del': 'x'}, {'t': '新しい', 'ins': 'x'}]
    # the deleted sentence between two kept ones is drawn with the one after it, struck through
    assert {'t': '消える文です。', 'del': 'y'} in says[1]['segs'] and says[1]['locked']
    gone = [u for u in units if u['kind'] == 'gone']
    assert gone and gone[0]['segs'] == [{'t': '全部消える段落です。', 'del': 'z'}]
    sug = {s['id']: s for s in S.suggestions_of(units)}
    assert sug['x']['ins'] == '新しい' and sug['x']['del'] == '古い' and sug['z']['del'] == '全部消える段落です。'


def test_top_part_keeps_pictures():
    doc = _doc(('◎サムネ\n', 'HEADING_2'), '絵の下の文\n', ('◎台本\n', 'HEADING_2'), '本文です。\n')
    doc['body']['content'][1]['paragraph']['elements'].insert(0, {'startIndex': 1, 'inlineObjectElement': {'inlineObjectId': 'i.0'}})
    doc['inlineObjects'] = {'i.0': {'inlineObjectProperties': {'embeddedObject': {'imageProperties': {'contentUri': 'https://x/img'}}}}}
    units = S.outline(doc)
    assert {'kind': 'image', 'src': 'https://x/img', 'id': 'i.0', 'para': 1, 'section': 'top'} in units


def _apply(text, reqs, base=1):
    """Apply delete / insert requests to a string the way the Docs API does (indices from ``base``)."""
    doc = list(text)
    for r in reqs:
        if 'deleteContentRange' in r:
            rg = r['deleteContentRange']['range']; del doc[rg['startIndex'] - base:rg['endIndex'] - base]
        elif 'insertText' in r:
            i = r['insertText']['location']['index'] - base; doc[i:i] = list(r['insertText']['text'])
    return ''.join(doc)


def test_accept_and_reject_write_what_docs_would():
    # 「で」 suggested out, 「なら」 suggested in: 「一括でなら36万円」 as stored
    text = '一括でなら36万円'
    runs = [(3, 4, 'del', 'で', {}, 'NORMAL_TEXT', None), (4, 6, 'ins', 'なら', {'bold': True}, 'NORMAL_TEXT', None)]
    assert _apply(text, S.decide_requests(runs, accept=True)[0]) == '一括なら36万円'
    assert _apply(text, S.decide_requests(runs, accept=False)[0]) == '一括で36万円'
    style = S.decide_requests(runs, accept=True)[1][0]['updateTextStyle']
    # 「で」 (index 3) is gone, so 「なら」 now starts at 3
    assert style['range'] == {'startIndex': 3, 'endIndex': 5} and style['textStyle'] == {'bold': True} and style['fields'] == '*'
    style = S.decide_requests(runs, accept=False)[1][0]['updateTextStyle']
    assert style['range'] == {'startIndex': 3, 'endIndex': 4}


def test_accepted_new_paragraph_keeps_both_paragraph_styles():
    runs = [(10, 15, 'ins', '見出し\n', {}, 'HEADING_3', 'NORMAL_TEXT')]
    reqs = S.decide_requests(runs, accept=True)[1]
    styles = [r['updateParagraphStyle'] for r in reqs if 'updateParagraphStyle' in r]
    assert [x['paragraphStyle']['namedStyleType'] for x in styles] == ['HEADING_3', 'NORMAL_TEXT']


def test_emptying_a_sentence_deletes_it_or_its_paragraph():
    doc = _doc(('◎台本\n', 'HEADING_2'), '一つ目です。 二つ目です。\n', 'ひとりの段落です。\n', '最後です。\n')
    # the last element needs endIndex like the Docs API gives
    for el in doc['body']['content']:
        p = el['paragraph']; n = sum(S._units16(c) for e in p['elements'] for c in e['textRun']['content'])
        el['endIndex'] = el['startIndex'] + n
    says = [u for u in S.outline(doc) if u['kind'] == 'say']
    first, alone = says[0], says[2]
    r = S.delete_requests(doc, first)[0]['deleteContentRange']['range']
    assert r['endIndex'] - r['startIndex'] == len('一つ目です。 ')          # the space after it goes too
    r = S.delete_requests(doc, alone)[0]['deleteContentRange']['range']
    para = doc['body']['content'][alone['para']]
    assert (r['startIndex'], r['endIndex']) == (para['startIndex'], para['endIndex'])   # with its newline


def _ends(doc):
    for el in doc['body']['content']:
        p = el['paragraph']; n = sum(S._units16(c) for e in p['elements'] for c in e['textRun']['content'])
        el['endIndex'] = el['startIndex'] + n
    return doc


def test_every_paragraph_shows_exactly_the_doc_text():
    # The screen is one editing surface (11/19): what it draws for each paragraph must be the doc's own text, so a
    # change can be sent as「these paragraphs read X, now read Y」.
    doc = _ends(_doc(('台本 第1稿\n', 'TITLE'), ('◎サムネ\n', 'HEADING_2'), 'A（本命）\n', '\n', ('◎台本\n', 'HEADING_2'),
                     ('【1】はじめに\n', 'HEADING_2'), [('［笑顔で］\n', BLUE, {})],
                     [('中村です。  今日は', {}, {}), ('古い', {}, {'suggestedDeletionIds': ['x']}),
                      ('新しい', {}, {'suggestedInsertionIds': ['y']}), ('話です。 \n', {'bold': True}, {})],
                     '　\n', '最後です。\n'))
    units = S.outline(doc)
    shown = {}
    for u in units:
        if u['kind'] == 'image': continue
        assert 'para' in u and 'segs' in u, u
        shown[u['para']] = shown.get(u['para'], '') + ''.join(s['t'] for s in u['segs'])
    assert sorted(shown) == list(range(len(doc['body']['content'])))
    for pi, text in shown.items():
        assert S._para_span(doc, pi, pi)[0] == text


def test_typing_next_to_a_suggestion_is_allowed_but_not_inside_it():
    doc = _ends(_doc(('◎台本\n', 'HEADING_2'),
                     [('前の', {}, {}), ('古い', {}, {'suggestedDeletionIds': ['x']}), ('文です。\n', {}, {})]))
    old, pos, _, locked = S._para_span(doc, 1, 1)
    assert old == '前の古い文です。'
    assert not S.touches_suggestion(old, '前の古い文でした。', locked)
    assert not S.touches_suggestion(old, 'すごく前の古い文です。', locked)
    assert S.touches_suggestion(old, '前の古文です。', locked)
    assert S.touches_suggestion(old, '前の古xい文です。', locked)


def test_enter_and_joining_paragraphs_write_newlines():
    doc = _ends(_doc(('◎台本\n', 'HEADING_2'), '一つ目です。二つ目です。\n', '三つ目です。\n'))
    old, pos, bm, _ = S._para_span(doc, 1, 2)
    assert old == '一つ目です。二つ目です。\n三つ目です。'
    body = '◎台本\n一つ目です。二つ目です。\n三つ目です。\n'
    split = S.replace_requests(pos, old, '一つ目です。\n二つ目です。\n三つ目です。', bm, '0' * 20)
    assert _apply(body, split) == '◎台本\n一つ目です。\n二つ目です。\n三つ目です。\n'
    joined = S.replace_requests(pos, old, '一つ目です。二つ目です。三つ目です。', bm, '0' * 20)
    assert _apply(body, joined) == '◎台本\n一つ目です。二つ目です。三つ目です。\n'


def test_bold_is_written_only_where_the_screen_changed_it():
    doc = _ends(_doc(('◎台本\n', 'HEADING_2'), '大事な話です。\n'))
    old, pos, bm, _ = S._para_span(doc, 1, 1)
    reqs = S.replace_requests(pos, old, old, '0' * 7, '0011000')
    st = [r['updateTextStyle'] for r in reqs]
    assert len(st) == 1 and st[0]['textStyle'] == {'bold': True}
    assert (st[0]['range']['startIndex'] - pos[0], st[0]['range']['endIndex'] - pos[0]) == (2, 4)


def test_anchor_note_names_the_suggestion_a_comment_is_about(tmp_path, monkeypatch):
    """11/20: a comment written on a suggestion's card reaches Dan with that suggestion, and the rule to replace
    Dan's own old suggestion instead of piling a second one on it."""
    from app.services import script_listen as S
    monkeypatch.setattr(S, 'ANCHORS', tmp_path / 'anchors.json')
    monkeypatch.setattr(S, 'STATE', tmp_path)
    S._remember_anchor('c1', start=10, sentence='一括なら36万円です。', doc_id='d',
                       suggestion=S._clean_suggestion({'id': 's1', 'ins': 'なら', 'del': 'で'}))
    S._remember_anchor('c2', start=20, sentence='別の文。', doc_id='d')
    note = S.anchor_note(['c1', 'c2'])
    assert '文「一括なら36万円です。」' in note and '文「別の文。」' in note
    assert 'c1: 提案（置き換え「で」→「なら」）' in note
    assert 'c2: 提案' not in note
    assert '却下してから' in note
    # a reply on the card of Dan's new suggestion moves the thread on to it, keeping where it was written
    S._remember_anchor('c1', doc_id='d', suggestion=S._clean_suggestion({'id': 's2', 'ins': 'の場合は', 'del': ''}))
    a = S._anchors()['c1']
    assert a['suggestion']['id'] == 's2' and a['sentence'] == '一括なら36万円です。'
    assert '提案（足す「の場合は」）' in S.anchor_note(['c1'])
    assert S.anchor_note(['c2']).count('提案') == 0


def test_activity_lists_dans_work_on_the_doc(tmp_path, monkeypatch):
    """The screen's work monitor: the one working first, English notes and the answer's echo left out, steps in words,
    long-ended answers not shown, other docs not shown (11/20)."""
    import json as J
    import time as T
    from datetime import datetime, timezone
    from app.services import gdoc_events as E
    monkeypatch.setattr(E, 'ROOT', tmp_path)
    iso = lambda t: datetime.fromtimestamp(t, timezone.utc).isoformat()
    now = T.time()
    jobs = tmp_path / 'jobs'; jobs.mkdir()
    def batch(bid, file_id, status, cid, events, updated):
        with E.db() as c:
            c.execute('INSERT INTO batches(id,file_id,payload,status,created) VALUES(?,?,?,?,?)',
                      (bid, file_id, J.dumps([{'comment_id': cid}]), status, iso(updated - 60)))
        (jobs / f'{bid}.json').write_text(J.dumps({'created_at': iso(updated - 60), 'updated_at': iso(updated), 'events': events}))
    ans = '直しました。' * 120
    batch('a', 'DOC', 'completed', 'c1', [
        {'seq': 1, 'kind': 'progress', 'text': '作業を始めています', 'at': iso(now - 100)},
        {'seq': 2, 'kind': 'progress', 'text': 'Menu is open; click 提案.', 'at': iso(now - 90)},
        {'seq': 3, 'kind': 'tool', 'text': 'Bash', 'label': 'コマンド実行: python scripts/script_learning.py before --file DOC', 'at': iso(now - 80)},
        {'seq': 4, 'kind': 'progress', 'text': ans[:500], 'at': iso(now - 70)},
        {'seq': 5, 'kind': 'result', 'text': ans, 'at': iso(now - 70)}], now - 70)
    batch('b', 'DOC', 'running', 'c2', [{'seq': 1, 'kind': 'progress', 'text': '作業を始めています', 'at': iso(now - 5)}], now - 5)
    batch('old', 'DOC', 'completed', 'c3', [], now - S.DONE_SHOWN - 60)
    batch('other', 'OTHER', 'running', 'c4', [], now)
    out = S.activity('DOC')['jobs']
    assert [j['id'] for j in out] == ['b', 'a']
    a = out[1]
    assert a['comment_ids'] == ['c1'] and a['status'] == 'completed'
    assert [e['kind'] for e in a['events']] == ['progress', 'tool', 'result']
    assert a['events'][1]['say'] == '直す前の本文を記録しています'


def _with_picture(doc, para, oid, uri='https://x/img', **marks):
    el = doc['body']['content'][para]
    start = el['paragraph']['elements'][0]['startIndex']
    for e in el['paragraph']['elements']: e['startIndex'] += 1
    for later in doc['body']['content'][para + 1:]:
        later['startIndex'] += 1
        for e in later['paragraph']['elements']: e['startIndex'] += 1
    el['paragraph']['elements'].insert(0, {'startIndex': start, 'endIndex': start + 1, 'inlineObjectElement': {'inlineObjectId': oid, **marks}})
    doc.setdefault('inlineObjects', {})[oid] = {'inlineObjectProperties': {'embeddedObject': {
        'imageProperties': {'contentUri': uri}, 'size': {'width': {'magnitude': 468, 'unit': 'PT'}}}}}
    for el in doc['body']['content']:
        els = el['paragraph']['elements']
        el['endIndex'] = els[-1]['startIndex'] + (1 if 'inlineObjectElement' in els[-1] else sum(S._units16(c) for c in els[-1]['textRun']['content']))
    return doc


def test_pictures_in_the_script_show_where_they_are():
    # 11/20: the screenshots under a comment line were in the doc but only the top part showed pictures
    doc = _doc(('◎台本\n', 'HEADING_2'), '［コメントを画面に出す］\n', '\n', '次の文です。\n')
    _with_picture(doc, 2, 'kix.a', suggestedInsertionIds=['s1'])
    units = S.outline(doc)
    for n, u in enumerate(units): u['n'] = n
    kinds = [u['kind'] for u in units]
    pic = next(u for u in units if u['kind'] == 'image')
    assert kinds.index('image') > kinds.index('note') and kinds.index('image') < kinds.index('say')
    assert pic['id'] == 'kix.a' and pic['ins'] == 's1' and pic['para'] == 2 and 'section' not in pic
    assert {'id': 's1', 'ins': '［画像］', 'del': '', 'n': pic['n'], 'by': 'doc'} in S.suggestions_of(units)


def test_a_suggested_picture_is_written_again_plainly_when_taken():
    runs = [(10, 11, 'ins', '', {}, 'NORMAL_TEXT', None, {'uri': 'https://x/img', 'size': {'w': 1}}),
            (11, 12, 'ins', '\n', {}, 'NORMAL_TEXT', 'NORMAL_TEXT')]
    text, _ = S.decide_requests(runs, True)
    assert {'insertInlineImage': {'location': {'index': 10}, 'uri': 'https://x/img', 'objectSize': {'w': 1}}} in text
    assert text[-2] == {'deleteContentRange': {'range': {'startIndex': 10, 'endIndex': 11}}}
    gone, _ = S.decide_requests(runs, False)
    assert not any('insertInlineImage' in r for r in gone)
    assert {'deleteContentRange': {'range': {'startIndex': 10, 'endIndex': 11}}} in gone


def test_a_pasted_picture_goes_in_a_new_plain_paragraph_after_the_cursor():
    doc = _doc(('◎台本\n', 'HEADING_2'), ('見出し\n', 'HEADING_3'), '次の文です。\n')
    for el in doc['body']['content']:
        el['endIndex'] = el['startIndex'] + sum(S._units16(c) for c in el['paragraph']['elements'][0]['textRun']['content'])
    end = doc['body']['content'][1]['endIndex']
    reqs = S.image_requests(doc, 1, 'https://dan/api/v1/files/a.png', 300)
    assert reqs[0] == {'insertText': {'location': {'index': end - 1}, 'text': '\n'}}
    assert reqs[1]['updateParagraphStyle']['paragraphStyle'] == {'namedStyleType': 'NORMAL_TEXT'}
    assert reqs[2]['insertInlineImage']['location'] == {'index': end}
    import pytest
    with pytest.raises(S.ListenError): S.image_requests(doc, 9, 'u', 300)


def test_taking_a_picture_out_takes_its_empty_paragraph_too():
    doc = _doc(('◎台本\n', 'HEADING_2'), '\n', '次の文です。\n')
    _with_picture(doc, 1, 'kix.p')
    el = doc['body']['content'][1]
    assert S.image_delete_requests(doc, 'kix.p') == [{'deleteContentRange': {'range': {'startIndex': el['startIndex'], 'endIndex': el['endIndex']}}}]
    doc2 = _with_picture(_doc(('◎台本\n', 'HEADING_2'), '\n', '次の文です。\n'), 1, 'kix.q', suggestedInsertionIds=['s'])
    import pytest
    with pytest.raises(S.ListenError): S.image_delete_requests(doc2, 'kix.q')
    with pytest.raises(S.ListenError): S.image_delete_requests(doc, 'kix.none')


def test_accept_all_takes_a_suggested_picture(tmp_path, monkeypatch):
    # 11/20: 「すべて承認」 gave 500 on the YouTube script, which had Dan's four screenshots in as a suggestion
    doc = _doc(('◎台本\n', 'HEADING_2'), '［コメントを画面に出す］\n', '\n', '次の文です。\n')
    _with_picture(doc, 2, 'kix.a', suggestedInsertionIds=['s1'])
    doc['revisionId'], doc['_account'] = 'r1', 'x'
    monkeypatch.setattr(S, 'OWNER_SUGS', tmp_path / 'sugs.json')
    monkeypatch.setattr(S, 'STATE', tmp_path)
    monkeypatch.setattr(S, 'fetch', lambda d: doc)
    monkeypatch.setattr(S, '_follow', lambda d: None)
    monkeypatch.setattr(S, '_log_owner_action', lambda *a, **k: None)
    sent = []
    monkeypatch.setattr(S, '_docs', lambda m, path, acc, body=None, params=None: sent.append(body) or {})
    assert S.accept_all('d') == {'accepted': 1, 'failed': 0}
    reqs = sent[0]['requests']
    at = doc['body']['content'][2]['paragraph']['elements'][0]['startIndex']
    assert reqs[0] == {'deleteContentRange': {'range': {'startIndex': at, 'endIndex': at + 1}}}
    assert reqs[1]['insertInlineImage']['uri'] == 'https://x/img' and reqs[1]['insertInlineImage']['location'] == {'index': at}


def test_accept_all_takes_out_a_picture_suggested_out(tmp_path, monkeypatch):
    doc = _doc(('◎台本\n', 'HEADING_2'), '［コメントを画面に出す］\n', '\n', '次の文です。\n')
    _with_picture(doc, 2, 'kix.a', suggestedDeletionIds=['s2'])
    doc['revisionId'], doc['_account'] = 'r1', 'x'
    monkeypatch.setattr(S, 'OWNER_SUGS', tmp_path / 'sugs.json')
    monkeypatch.setattr(S, 'STATE', tmp_path)
    monkeypatch.setattr(S, 'fetch', lambda d: doc)
    monkeypatch.setattr(S, '_follow', lambda d: None)
    monkeypatch.setattr(S, '_log_owner_action', lambda *a, **k: None)
    sent = []
    monkeypatch.setattr(S, '_docs', lambda m, path, acc, body=None, params=None: sent.append(body) or {})
    assert S.accept_all('d') == {'accepted': 1, 'failed': 0}
    assert not any('insertInlineImage' in r for r in sent[0]['requests'])


def test_reject_all_takes_suggested_pictures_back(tmp_path, monkeypatch):
    # 11/20 本人「全却下ボタンも作って」: an added picture goes, a picture suggested out stays
    doc = _doc(('◎台本\n', 'HEADING_2'), '［コメントを画面に出す］\n', '\n', '\n', '次の文です。\n')
    _with_picture(doc, 2, 'kix.a', suggestedInsertionIds=['s1'])
    _with_picture(doc, 3, 'kix.b', uri='https://x/kept', suggestedDeletionIds=['s2'])
    doc['revisionId'], doc['_account'] = 'r1', 'x'
    monkeypatch.setattr(S, 'OWNER_SUGS', tmp_path / 'sugs.json')
    monkeypatch.setattr(S, 'STATE', tmp_path)
    monkeypatch.setattr(S, 'fetch', lambda d: doc)
    monkeypatch.setattr(S, '_follow', lambda d: None)
    logged = []
    monkeypatch.setattr(S, '_log_owner_action', lambda *a, **k: logged.append(k['action']))
    sent = []
    monkeypatch.setattr(S, '_docs', lambda m, path, acc, body=None, params=None: sent.append(body) or {})
    assert S.reject_all('d') == {'rejected': 2, 'failed': 0}
    puts = [r['insertInlineImage']['uri'] for r in sent[0]['requests'] if 'insertInlineImage' in r]
    assert puts == ['https://x/kept'] and logged == ['reject', 'reject']


def test_activity_lights_only_what_dans_browser_touches_now(tmp_path, monkeypatch):
    """11/20 本人「今その瞬間実際に操作したり編集したりしている場所が光るべき。考えているだけの時は光るべきじゃない」."""
    import json as J
    import time as T
    from datetime import datetime, timezone
    from app.services import gdoc_events as E
    from app.mcp_server import _touch_words
    monkeypatch.setattr(E, 'ROOT', tmp_path)
    iso = lambda t: datetime.fromtimestamp(t, timezone.utc).isoformat()
    now = T.time()
    jobs = tmp_path / 'jobs'; jobs.mkdir()
    words = _touch_words('browser', {'action': 'evaluate', 'expression':
                                     'const OPS=[{find:"全く治らなかったんです。子どもだったので",text:"全く治らなかったんです。"}];x(1)'})
    assert words == ['全く治らなかったんです。子どもだったので', '全く治らなかったんです。']
    assert _touch_words('browser', {'action': 'click', 'ref': '@e1'}) == []
    assert _touch_words('browser', {'action': 'evaluate', 'expression': 'document.title'}) == []
    def job(bid, **st):
        with E.db() as c:
            c.execute('INSERT INTO batches(id,file_id,payload,status,created) VALUES(?,?,?,?,?)',
                      (bid, 'DOC', J.dumps([{'comment_id': bid}]), 'running', iso(now - 60)))
        (jobs / f'{bid}.json').write_text(J.dumps({'created_at': iso(now - 60), 'updated_at': iso(now), 'state': 'running', 'events': [], **st}))
    job('typing', current_tool={'name': 'browser', 'touch': words})
    job('thinking', current_tool={'name': 'Bash'}, last_tool={'name': 'browser', 'touch': words, 'at': iso(now - 30)})
    job('just', current_tool=None, last_tool={'name': 'browser', 'touch': words, 'at': iso(now - 1)})
    out = {j['id']: j['touch'] for j in S.activity('DOC')['jobs']}
    assert out == {'typing': {'words': words, 'live': True}, 'thinking': None, 'just': {'words': words, 'live': False}}


def test_a_write_that_lost_the_race_is_tried_again(monkeypatch):
    # 11/21: Docs says「The required revision ID … does not match the latest revision.」; that came out as 500 and the
    # screen threw away what the owner had typed while Dan wrote to the doc.
    from app.services import gdoc_drive as G
    import httpx
    req = httpx.Request('POST', 'https://docs.googleapis.com/v1/documents/d:batchUpdate')
    stale = httpx.Response(400, request=req, json={'error': {'code': 400, 'message': "The required revision ID 'AB' does not match the latest revision.", 'status': 'INVALID_ARGUMENT'}})
    monkeypatch.setattr(S, '_token', lambda account: 't')
    monkeypatch.setattr(G._client, 'request', lambda *a, **k: stale)
    with pytest.raises(S.Stale) as e:
        S._docs('POST', 'd:batchUpdate', 'x', body={})
    assert e.value.status == 409
    calls = []
    @S._retry_stale
    def write():
        calls.append(1)
        if len(calls) < 3: raise S.Stale()
        return 'ok'
    monkeypatch.setattr(S.time, 'sleep', lambda s: None)
    assert write() == 'ok' and len(calls) == 3


def test_pasting_over_the_script_heading_keeps_it():
    # 12/2: the owner selected 「◎台本」 to the end and pasted a new script; the heading went and nothing was read.
    old = '◎台本\n▼1 冒頭\n古い文です。'
    new, mask, kept = S.keep_script_heading(old, '新しい台本です。\n\n次の文です。', '1' + '0' * 13)
    assert kept and new == '◎台本\n新しい台本です。\n\n次の文です。'
    assert len(mask) == len(new) and mask[len('◎台本\n')] == '1'
    units = S.outline(_doc('◎サムネ', '◎タイトル', '題です', *new.split('\n')))
    assert [u['speak'] for u in units if u['kind'] == 'say'] == ['新しい台本です。', '次の文です。']


def test_script_heading_kept_below_unchanged_lines_and_left_alone_otherwise():
    old = '題です\n\n◎台本\n古い文です。'
    assert S.keep_script_heading(old, '題です\n\n新しい文です。')[0] == '題です\n\n◎台本\n新しい文です。'
    # The lines above changed as well: it goes where the change starts.
    assert S.keep_script_heading(old, '題です\n別の題\n新しい文。')[0] == '題です\n◎台本\n別の題\n新しい文。'
    # Typed again by the owner, or never in the change: nothing is added.
    assert S.keep_script_heading(old, '◎台本\n新しい文。')[2] is False
    assert S.keep_script_heading('古い文です。', '新しい文です。') == ('新しい文です。', '', False)


def test_sentences_pasted_over_a_heading_become_plain_text():
    # 12/2: dialogue pasted over 「▼」 headings kept their heading style and was not read.
    reqs = S.replace_requests([10, 13, 14, 16], '▼1x', '新しい文です。\n\n▼2 次', '000', '0' * 12)
    plain = [r['updateParagraphStyle']['range'] for r in reqs if 'updateParagraphStyle' in r]
    assert plain == [{'startIndex': 10, 'endIndex': 18}, {'startIndex': 18, 'endIndex': 19}]
    # Words changed inside an existing paragraph leave its style alone.
    assert not [r for r in S.replace_requests([10, 11, 12, 13], '古い文', '新しい文。', '000', '00000')
                if 'updateParagraphStyle' in r]


def test_character_tags_are_not_read_and_give_their_voice(tmp_path, monkeypatch):
    # 12/2 本人「#ヨダ #スヤ…読み上げちゃう。読み上げない登場人物の札を」「男女2種類ずつ…切り替えて」
    doc = _doc(('◎台本\n', 'HEADING_2'), '＃ヨダ\n', 'スヤさんお疲れ様です。\n', '\n', '#スヤ\n', 'そうだね。いいよ。\n',
               '＃ヨダ ＃スヤ の対談\n')
    units = S.outline(doc)
    assert [u['name'] for u in units if u['kind'] == 'speaker'] == ['ヨダ', 'スヤ']
    says = [u for u in units if u['kind'] == 'say']
    assert [(u['speak'], u.get('who')) for u in says] == [
        ('スヤさんお疲れ様です。', 'ヨダ'), ('そうだね。', 'スヤ'), ('いいよ。', 'スヤ'), ('＃ヨダ ＃スヤ の対談', 'スヤ')]
    monkeypatch.setattr(S, 'CAST', tmp_path)
    doc_id = 'x' * 20
    # Not chosen yet: the first character takes the voice of lines without one, the next one another voice.
    assert [(c['name'], c['voice']) for c in S.cast_of(doc_id, units, 'aida-calm')] == [('ヨダ', 'aida-calm'), ('スヤ', 'fumifumi')]
    S.set_cast(doc_id, 'ヨダ', 'fumifumi')
    # Chosen voices are kept; the other character does not take the same voice.
    assert [(c['name'], c['voice']) for c in S.cast_of(doc_id, units, 'aida-calm')] == [('ヨダ', 'fumifumi'), ('スヤ', 'aida-calm')]
    with pytest.raises(S.ListenError):
        S.set_cast(doc_id, 'ヨダ', 'm1')
    assert {v['gender'] for v in S.VOICES} == {'m', 'f'} and len(S.VOICES) == 5


def test_owner_voice_is_offered_but_not_handed_out(tmp_path, monkeypatch):
    # 12/16 本人「台本は俺の声（ポルノアンチの声）でも読み上げれるようにしてほしいね」
    assert 'pornanti' in S.VOICE_IDS and S.OWN_VOICES == {'pornanti'}
    monkeypatch.setattr(S, 'CAST', tmp_path)
    doc = _doc(('◎台本\n', 'HEADING_2'), '＃A\n', 'はい。\n', '＃B\n', 'うん。\n', '＃C\n', 'ええ。\n', '＃D\n', 'そう。\n', '＃E\n', 'へえ。\n')
    units = S.outline(doc)
    # Read in the owner's voice, the first character takes it; the others are given the fast voices only.
    voices = [c['voice'] for c in S.cast_of('y' * 20, units, 'pornanti')]
    assert voices[0] == 'pornanti' and 'pornanti' not in voices[1:]
    voices = [c['voice'] for c in S.cast_of('z' * 20, units, 'aida-calm')]
    assert 'pornanti' not in voices
    S.set_cast('y' * 20, 'B', 'pornanti')          # chosen by the owner, it is kept
    assert S.cast_of('y' * 20, units, 'aida-calm')[1]['voice'] == 'pornanti'


def test_owner_voice_goes_to_its_own_engine(tmp_path, monkeypatch):
    import io, wave
    buf = io.BytesIO()
    with wave.open(buf, 'wb') as w:
        w.setnchannels(1); w.setsampwidth(2); w.setframerate(48000); w.writeframes(b'\x10\x27' * 4800)
    asked = []
    monkeypatch.setattr(S, 'CACHE', tmp_path)
    monkeypatch.setattr(S, '_own_voice_wav', lambda speak: asked.append(speak) or buf.getvalue())
    monkeypatch.setattr(S, '_wake_engine', lambda: pytest.fail('the AivisSpeech engine is not used for the owner voice'))
    key = S.synthesize('僕は11年以上ポルノ中毒に悩んでいました。', 'pornanti', 's')
    assert asked == ['僕は11年以上ポルノ中毒に悩んでいました。'] and (tmp_path / f'{key}.mp3').exists()
    assert S._meta(key)['voice'] == 'pornanti'
