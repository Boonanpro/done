"""The city's forecast is read from the agency's files (app/services/jma_weather.py)."""
from app.services import jma_weather as jma

AREA = {'offices': {'130000': {'name': '東京都', 'children': ['130010']}, '340000': {'name': '広島県', 'children': ['340020']},
                    '280000': {'name': '兵庫県', 'children': ['280010']}},
        'class10s': {'130010': {'parent': '130000'}, '340020': {'parent': '340000'}, '280010': {'parent': '280000'}},
        'class15s': {'a': {'parent': '130010'}, 'b': {'parent': '340020'}, 'c': {'parent': '280010'}},
        'class20s': {'1': {'name': '府中市', 'parent': 'a'}, '2': {'name': '府中市', 'parent': 'b'}, '3': {'name': '尼崎市', 'parent': 'c'}}}


def test_a_city_is_found_by_its_name_and_a_shared_name_is_asked_back():
    assert jma.find(AREA, '兵庫県尼崎市') == jma.find(AREA, '尼崎') == [('尼崎市', '280010', '280000')]
    assert len(jma.find(AREA, '府中市')) == 2
    assert jma.find(AREA, '広島県府中市') == [('府中市', '340020', '340000')]
    assert jma.find(AREA, 'ソウル') == []


def test_a_day_has_the_region_and_its_own_station():
    def series(times, areas): return {'timeDefines': times, 'areas': areas}
    data = [{'reportDatetime': '2026-12-22T05:00:00+09:00', 'timeSeries': [
        series(['2026-12-22T05:00:00+09:00'], [{'area': {'code': '280020'}, 'weathers': ['雪']}, {'area': {'code': '280010'}, 'weathers': ['晴れ　後　くもり']}]),
        series(['2026-12-22T06:00:00+09:00', '2026-12-22T12:00:00+09:00'], [{'area': {'code': '280010'}, 'pops': ['0', '20']}]),
        series(['2026-12-22T09:00:00+09:00', '2026-12-22T00:00:00+09:00', '2026-12-23T00:00:00+09:00', '2026-12-23T09:00:00+09:00'],
               [{'area': {'code': '1'}, 'temps': ['1', '1', '-3', '2']}, {'area': {'code': '2'}, 'temps': ['12', '12', '4', '15']}])]}]
    out = jma.digest('兵庫県 尼崎市', '280010', [{'class10': '280010', 'amedas': ['2']}], data, None)
    today, tomorrow = out['days']['2026-12-22'], out['days']['2026-12-23']
    assert today == {'天気': '晴れ 後 くもり', '降水確率': ['6時から0%', '12時から20%'], '最高気温': '12度'}   # the high given twice is no low
    assert tomorrow == {'最高気温': '15度', '最低気温': '4度'}
