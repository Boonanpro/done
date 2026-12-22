"""The forecast of a Japanese city from the Japan Meteorological Agency (2026-12-22).

Why: 「今日の天気は」 is what the owner asks most of the short questions, and the lookup answered it from web searches: 6-42 s,
the slow ones waiting for a forecast site's page that did not open in 8 s. The agency's own forecast files answer in under
a second. Only the city's name is asked about; the owner's coordinates are not sent anywhere.
"""
import asyncio
import re
import time

import httpx

BASE = 'https://www.jma.go.jp/bosai'
# These two regions have no file of their own: their forecast is in the neighbouring office's file.
FILE_OF = {'014030': '014100', '460040': '460100'}
TOOL = {'type': 'function', 'name': 'weather_forecast',
        'description': '日本の市区町村の天気予報を気象庁から直接読む（1秒弱）。今日・明日・あさっての天気と降水確率・気温、その先1週間。日本の天気はまずこれを使い、これで答えが出たら検索しない。海外は web_search。',
        'parameters': {'type': 'object', 'properties': {'city': {'type': 'string', 'description': '市区町村の名前。都道府県も付ける（例: 兵庫県尼崎市、東京都港区）'}},
                       'required': ['city'], 'additionalProperties': False}}
_areas = {'at': 0.0}


async def _get(client, path):
    r = await client.get(f'{BASE}/{path}')
    r.raise_for_status()
    return r.json()


async def _load(client):
    if time.monotonic() - _areas['at'] > 86400 or 'area' not in _areas:
        area, stations = await asyncio.gather(_get(client, 'common/const/area.json'), _get(client, 'forecast/const/forecast_area.json'))
        _areas.update(area=area, stations=stations, at=time.monotonic())
    return _areas['area'], _areas['stations']


def find(area, city):
    """[(name, class10 code, office code)] of the places the words name; more than one when the name is shared."""
    said = re.sub(r'\s', '', str(city or ''))
    offices, regions = area['offices'], area['class10s']

    def region_of(code):
        return area['class15s'][area['class20s'][code]['parent']]['parent']

    def office_of(region):
        return regions[region]['parent']
    hits = []
    for code, row in area['class20s'].items():
        name = row['name']
        bare = re.sub(r'[市区町村]$', '', name)
        if name in said or (len(bare) > 1 and re.sub(r'^.{2,3}[都道府県]', '', said) == bare):
            hits.append((name, code))
    if not hits:   # a part of a city the agency splits (「〇〇市北部」)
        hits = [(row['name'], code) for code, row in area['class20s'].items()
                if (m := re.search(r'([^都道府県]+市)', said)) and row['name'].startswith(m.group(1))]
    longest = max((len(n) for n, _ in hits), default=0)
    hits = [(n, c) for n, c in hits if len(n) == longest]
    out = {(n, region_of(c), office_of(region_of(c))) for n, c in hits}
    named = {h for h in out if re.sub(r'[都府県]$', '', offices[h[2]]['name']) in said}
    if named:
        out = named
    if not out:   # only the prefecture was named: its first region, where the prefectural capital's forecast is
        out = {(o['name'], o['children'][0], code) for code, o in offices.items() if re.sub(r'[都府県]$', '', o['name']) in said}
    return sorted(out)


def _tidy(text, joint=''):
    return re.sub(r'[\s　]+', joint, str(text or '')).strip()


def digest(place, region, stations, data, overview):
    """What the forecast says of the region, one row a day."""
    short, week = data[0], data[1] if len(data) > 1 else {'timeSeries': []}
    codes = next((s.get('amedas') or [] for s in stations if s.get('class10') == region), [])
    days = {}

    def row(at): return days.setdefault(at[:10], {})

    def pick(series, wanted):
        return next((a for a in series['areas'] if a['area']['code'] in wanted), None)
    for series in short['timeSeries']:
        a = pick(series, [region, *codes])
        if a is None: continue
        for i, at in enumerate(series['timeDefines']):
            if 'weathers' in a: row(at)['天気'] = _tidy(a['weathers'][i], ' ')
            if 'pops' in a: row(at).setdefault('降水確率', []).append(f'{int(at[11:13])}時から{a["pops"][i]}%')
        if 'temps' in a:
            by = {}
            for at, value in zip(series['timeDefines'], a['temps']): by.setdefault(at[:10], []).append((at[11:13], value))
            for day, values in by.items():
                # 00:00 is the morning's low and 09:00 the day's high. Once the low is past, the agency gives the high twice.
                low, high = next((v for h, v in values if h == '00'), ''), next((v for h, v in values if h == '09'), '')
                if high: days.setdefault(day, {})['最高気温'] = high + '度'
                if low and low != high: days.setdefault(day, {})['最低気温'] = low + '度'
    for series in week['timeSeries']:
        a = pick(series, [region, *codes]) or (series['areas'][0] if len(series['areas']) == 1 else None)
        if a is None: continue
        for i, at in enumerate(series['timeDefines']):
            for key, name, unit in (('pops', '降水確率', '%'), ('tempsMax', '最高気温', '度'), ('tempsMin', '最低気温', '度')):
                value = (a.get(key) or [''] * 9)[i]
                if value and name not in row(at): row(at)[name] = value + unit
    return {'place': place, 'issued': short['reportDatetime'], 'days': {k: v for k, v in sorted(days.items()) if v},
            'overview': _tidy((overview or {}).get('text')),
            'note': '気象庁の発表のまま。夕方の発表からは今日の気温は載らない（載っていない気温は言わないか、明日の分だと言う）。',
            'source': {'title': '気象庁 天気予報', 'url': 'https://www.jma.go.jp/bosai/forecast/'}}


async def forecast(city):
    try:
        async with httpx.AsyncClient(timeout=6) as client:
            area, stations = await _load(client)
            found = find(area, city)
            if not found:
                return {'error': f'「{city}」は気象庁の市区町村の一覧に無い。市区町村の名前で聞き直すか、海外なら web_search で調べる。'}
            if len({f[2] for f in found}) > 1:
                return {'error': '同じ名前の市区町村が複数ある。都道府県を付けて呼び直す。', 'candidates': [area['offices'][o]['name'] + n for n, _, o in found]}
            name, region, office = found[0]
            file = FILE_OF.get(office, office)
            data, overview = await asyncio.gather(_get(client, f'forecast/data/forecast/{file}.json'),
                                                  _get(client, f'forecast/data/overview_forecast/{file}.json'), return_exceptions=True)
            if isinstance(data, BaseException): raise data
            return digest(area['offices'][office]['name'] + ' ' + name, region, stations.get(office) or stations.get(file) or [], data,
                          None if isinstance(overview, BaseException) else overview)
    except Exception as exc:
        return {'error': f'気象庁の予報を読めなかった（{type(exc).__name__}）。web_search で調べる。'}
