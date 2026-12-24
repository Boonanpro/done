"""One personal LINE talk as it really stands, both sides, read from the screen of the development Galaxy (read only).

Why (2026-12-22): Dan recommended the same reply to 一成さん twice, nine days after the owner had answered him himself. The
notifications (line_notices) hold only what came in, stamped with the time the Galaxy synced (here a day late), so
nothing Dan read could show the owner's own answer. The talk itself shows it: who wrote, the day and the time.

Never types into a talk, taps a message or sends. A talk with an unread message is not opened, because opening it
tells the other person it was read. Ends on the talk list, so later messages are not marked read, and puts a phone
that was asleep back to sleep.
"""
import re
import time
import xml.etree.ElementTree as ET
from datetime import datetime, timedelta

from app.services import line_notices as ln

DAY = re.compile(r'(?:(\d{4})年)?(\d{1,2})月(\d{1,2})日')
PAGES = 5
NOT_CONTENT = {'chat_ui_row_thumbnail', 'chat_ui_row_timestamp', 'chat_ui_row_read_count', 'chat_ui_sender_name',
               'chat_ui_row_normal_reaction_list_stub', 'chat_ui_linear_layout_meta_data', 'chat_ui_edited_and_read_container'}
MEDIA = (('image', '（写真）'), ('video', '（動画）'), ('sticker', '（スタンプ）'), ('audio', '（ボイスメッセージ）'), ('voice', '（ボイスメッセージ）'),
         ('file', '（ファイル）'), ('call', '（通話）'))


class Unavailable(Exception):
    """The talk could not be read; the message says why in the owner's language."""


def _nodes(xml):
    out = []
    for n in ET.fromstring(xml).iter('node'):
        a = n.attrib
        if a.get('package') != ln.PACKAGE:
            continue
        box = tuple(map(int, re.findall(r'\d+', a.get('bounds') or '')[:4]))
        out.append({'id': (a.get('resource-id') or '').split('/')[-1], 'text': (a.get('text') or '').strip(),
                    'desc': (a.get('content-desc') or '').strip(), 'box': box if len(box) == 4 else (0, 0, 0, 0)})
    return out


def _day(label, today):
    if label.startswith('今日'):
        return today
    if label.startswith('昨日'):
        return today - timedelta(days=1)
    m = DAY.search(label)
    if not m:
        return None
    try:
        day = today.replace(year=int(m[1]) if m[1] else today.year, month=int(m[2]), day=int(m[3]))
    except ValueError:
        return None
    return day if m[1] or day <= today else day.replace(year=day.year - 1)


def parse(nodes, today):
    """(messages and day separators in screen order, the day of the top row when LINE floats it)."""
    width = max((n['box'][2] for n in nodes), default=1080)
    items, row, floating, seen, after_rows = [], None, None, False, False

    def close():
        if row is None:
            return
        body = [n for n in row if n['id'] not in NOT_CONTENT and n['id'].startswith('chat_ui')
                and n['box'][2] > n['box'][0] > 0]   # a box from the very edge is a container, not the bubble
        texts = [n for n in row if n['id'] == 'chat_ui_message_text' and n['text']]
        text = texts[-1]['text'] if texts else ''
        if not text:
            text = next((word for n in body for key, word in MEDIA if key in n['id']), '')
            text = text or next((n['desc'] or n['text'] for n in body if n['desc'] or n['text']), '')
        if not body or not text:
            return
        stamp = next((n for n in row if n['id'] == 'chat_ui_row_timestamp'), None)
        left, right = min(n['box'][0] for n in body), width - max(n['box'][2] for n in body)
        # Our own bubble sits at the right edge with its time on the left; theirs is the mirror image.
        if stamp:
            mine = stamp['box'][0] < left
        elif any(n['id'] in ('chat_ui_row_thumbnail', 'chat_ui_sender_name') and n['box'][0] < width / 4 for n in row):
            mine = False
        else:
            mine = right < left
        sender = next((n['text'] for n in row if n['id'] == 'chat_ui_sender_name' and n['box'][0] < width / 4), '')
        items.append({'mine': mine, 'text': text, 'time': stamp['text'] if stamp else '', 'sender': '' if mine else sender})

    for n in nodes:
        if n['id'] == 'chat_ui_row_clicktarget':
            close()
            row, seen = [], True
        elif n['id'] == 'chat_ui_date_indicator_text':
            if after_rows:
                floating = _day(n['text'], today)
                continue
            close()
            row = None
            items.append({'day': _day(n['text'], today)})
        elif seen and n['id'].startswith(('chat_ui_announcement', 'chat_ui_scroll', 'chathistory', 'chat_ui_message_edit', 'chat_ui_camera')):
            close()
            row, after_rows = None, True
        elif row is not None:
            row.append(n)
    close()
    return items, floating


def _key(item):
    return ('day', item['day']) if 'day' in item else (item['mine'], item['text'])


def join(older, newer):
    """Two pages of one talk as one: the end of the older page is the start of the newer. The rows cut by the edge of the
    screen may differ, so up to two of them are passed over. None when the pages do not meet."""
    a, b = [_key(i) for i in older], [_key(i) for i in newer]
    for skip_old in range(3):
        for skip_new in range(3):
            end = a[:len(a) - skip_old]
            for size in range(min(len(end), len(b) - skip_new), 0, -1):
                if end[-size:] == b[skip_new:skip_new + size]:
                    if size == 1 and end[-1][0] != 'day' and len(b) > 2:
                        continue   # one equal short line (「了解」) is not proof that the pages meet
                    return older[:len(end) - size] + newer[skip_new:]
    return None


def dated(items, floating=None):
    """Messages with their day: a separator holds for everything below it."""
    day, out = floating, []
    for item in items:
        if 'day' in item:
            day = item['day']
        else:
            out.append({**item, 'day': day})
    return out


def _names(who):
    from app.services.chatwork_read import HONORIFICS
    seen = []
    for value in who if isinstance(who, (list, tuple)) else [who]:
        value = re.sub(r'\s+', ' ', str(value or '')).strip()
        plain = re.sub(r'[（(][^（）()]*[）)]\s*$', '', value).strip()   # 「〇〇（LINEグループ）」 as Dan writes a group in a card
        for name in (value, plain, HONORIFICS.sub('', plain)):
            if name and name not in seen:
                seen.append(name)
    return seen


def _open(phone, serial, names, group):
    """Leaves the talk open, or says why not. The talk is named exactly so, or is the only one whose name contains it."""
    def screen():
        return _nodes(phone._fast(serial).dump_hierarchy(compressed=True))

    def tap(node):
        x1, y1, x2, y2 = node['box']
        phone._tap(serial, (x1 + x2) // 2, (y1 + y2) // 2)

    phone._adb(serial, 'shell', 'am', 'start', '-a', 'android.intent.action.VIEW', '-d', 'line://nv/chat', ln.PACKAGE)
    time.sleep(2.5)   # LINE also syncs what the owner did on the other phone when it comes to the front
    bar = None
    for _ in range(6):
        nodes = screen()
        bar = next((n for n in nodes if n['id'] == 'main_tab_search_bar'), None)
        # The search bar scrolls away with the list; only the talk list itself is scrolled back to its top.
        if bar or not any(n['text'] == 'トーク' for n in nodes):
            break
        dev = phone._fast(serial)
        width, height = dev.window_size()
        dev.swipe(width // 2, int(height * .32), width // 2, int(height * .8), .15)
        time.sleep(1)
    if not bar:
        raise Unavailable('LINE のトーク一覧が開かなかった')
    unread = {r['talk'] for r in ln.now(serial) if not r.get('group')}
    for name in names:
        if name in unread and not group:
            raise Unavailable(f'「{name}」に未読がある。開くと既読が付くので開いていない')
    tap(bar)
    time.sleep(1)
    for name in names:
        phone._send_text(phone._fast(serial), serial, name, clear=True)
        time.sleep(1.5)
        section, hits, near = '', [], []
        nodes = screen()
        for i, n in enumerate(nodes):
            if n['id'] == 'title_text_view':
                section = n['text']
            elif n['id'] == 'name_text_view' and name in n['text'] and section.startswith('トーク'):
                many = i + 1 < len(nodes) and nodes[i + 1]['id'] == 'member_count_text_view'
                if many == group:
                    (hits if n['text'] == name else near).append(n)
        hits = hits or (near if len(name) > 1 else [])
        if len(hits) > 1:
            several = '、'.join(h['text'] for h in hits)
            raise Unavailable(f'「{name}」に当たるトークが{len(hits)}つある（{several}）')
        if hits:
            if hits[0]['text'] in unread and not group:
                raise Unavailable(f"「{hits[0]['text']}」に未読がある。開くと既読が付くので開いていない")
            tap(hits[0])
            time.sleep(1.5)
            title = next((n['text'] for n in screen() if n['id'] == 'header_title'), '')
            if title != hits[0]['text']:
                raise Unavailable(f'「{name}」のトークが開かなかった')
            return title
    raise Unavailable('LINE に「' + '」「'.join(names) + '」という名前のトークが見つからない')


def read(who, since=None, group=False, wait=45):
    """{'talk', 'messages': [{mine, text, time, day, sender}] oldest first, 'read_at'}. who: the talk's name, or several to
    try. since: read back at least to this moment (at most PAGES screens)."""
    from app.services import phone_control as phone, work_locks
    names, serial = _names(who), ln.SERIAL
    if not names:
        raise Unavailable('相手の名前が無い')
    # The room or job that calls may already hold the phone. Anyone else's use of it is waited for.
    held = work_locks.current_owner()
    owner = held or 'service:line-talk'
    if work_locks.acquire('device:phone', owner, 'LINEのトークの確認', limit=wait):
        raise Unavailable('スマホを別の作業が使っている')
    asleep = False
    try:
        if not any(d['serial'] == serial for d in phone.devices()):
            raise Unavailable('LINE を読むスマホ（S24）がつながっていない')
        asleep = not re.search(r'mWakefulness=Awake', phone._adb(serial, 'shell', 'dumpsys', 'power', timeout=10))
        phone.unlock(serial)
        if phone._keyguard_locked(serial):
            raise Unavailable('スマホの画面ロックが解けなかった')
        phone._quiet(serial)
        if phone._fast(serial) is None:
            raise Unavailable('スマホの画面を読む部品が動いていない')
        talk = _open(phone, serial, names, group)
        today = datetime.now(ln.JST).replace(hour=0, minute=0, second=0, microsecond=0)
        dev = phone._fast(serial)
        items, floating = parse(_nodes(dev.dump_hierarchy(compressed=True)), today)
        for _ in range(PAGES - 1):
            first = next((i['day'] for i in items if 'day' in i and i['day']), None)
            if first and (since is None or first <= since):
                break
            width, height = dev.window_size()
            dev.swipe(width // 2, int(height * .32), width // 2, int(height * .66), .3)
            time.sleep(1)
            older, top = parse(_nodes(dev.dump_hierarchy(compressed=True)), today)
            joined = join(older, items)
            if joined is None or len(joined) == len(items):
                break
            items, floating = joined, top
        messages = dated(items, floating)
        if not messages:
            raise Unavailable(f'「{talk}」のトークに読める発言が無かった')
        return {'talk': talk, 'messages': messages, 'read_at': time.time()}
    except (ln.Unavailable, OSError, ET.ParseError) as exc:
        raise Unavailable(f'スマホを読めなかった（{exc}）')
    finally:
        try:
            phone._adb(serial, 'shell', 'am', 'start', '-a', 'android.intent.action.VIEW', '-d', 'line://nv/chat', ln.PACKAGE)
            if asleep:
                phone._adb(serial, 'shell', 'input', 'keyevent', 'KEYCODE_SLEEP')
        except Exception:
            pass
        if not held:
            work_locks.release_owner(owner)
