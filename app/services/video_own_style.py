"""人ごとに決めた曲と見た目が、本人（みきさん）の指定なしに別の人の動画へ入っていないかを見る。

2026-12-30 みきさん「指定しない限り、ある手順や型が別の人の動画に入らないようにしてほしい」。こすもすさんのVSLは、
スヤさんのひな形（suya_kata）を読み込んで組み、曲・話題の帯・質問の札・題の書体がスヤさんのまま届いた。
その人の物は references/own-style.json に置く。どの動画でも使う手順や部品はここに載せない。"""
import json
import re


def owned() -> dict:
    from app.services import skill_versions
    path = skill_versions.skill_root() / 'talking-demo-editing' / 'references' / 'own-style.json'
    return json.loads(path.read_text(encoding='utf-8'))


def borrowed(case, seq, assets, styles=None) -> dict:
    """{項目: 説明}。case の動画に入っている、ほかの人の曲と見た目。case が None なら全員の物を見る。"""
    out = {}
    clips = [c for t in (seq or {}).get('tracks', []) for c in t.get('clips', [])]
    for owner, own in (owned() if styles is None else styles).items():
        if owner == case:
            continue
        def add(name, hits):
            if hits:
                at = min(c.get('timeline_start', 0) for c in hits)
                out[f'{owner}/{name}'] = f'{name}（{len(hits)}か所、最初は{int(at // 60)}:{int(at % 60):02d}）'
        for song in own.get('music', []):
            add('曲 ' + song, [c for c in clips if c.get('asset_id') and
                              song in ((assets.get(c['asset_id']) or {}).get('filename') or '')])
        for look in own.get('looks', []):
            add(look['name'], [c for c in clips if
                               ('label' in look and re.search(look['label'], c.get('label') or '')) or
                               ('font' in look and c.get('text') and isinstance(c.get('style'), dict)
                                and c['style'].get('font') == look['font'])])
    return out


def unapproved(found, notes, names, said) -> dict:
    """みきさんが「その人のこれを使って」と言った物を除いた残り。
    notes: 報告の borrow {項目: 本人の原文} / names: 案件 → 呼び名 / said(原文) -> 本人の発言にあるか"""
    if not isinstance(notes, dict):
        raise ValueError('borrow は項目ごとの本人の原文にしてください')
    left = {}
    for key, text in found.items():
        words = notes.get(key)
        words = words.strip() if isinstance(words, str) else ''
        owner = key.split('/', 1)[0]
        if len(words) < 8 or not any(n in words for n in names.get(owner, ())) or not said(words):
            left[key] = text
    return left
