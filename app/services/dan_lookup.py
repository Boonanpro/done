"""lookup / wait_until: fixed forms of what Dan used to hand-write in throwaway Python.

One month of Claude-room logs: 1,530 inline Python snippets, 451 of them only to read
Dan's own data (mail, room history, outbound message cards, artifacts, watches, site
inquiries) with a 19% failure rate, and 2 hours spent in `sleep` polling a URL or a file.
Both tools live in the shared dan-tools layer so every model backend and voice-delegated
work get them. lookup is read-only and scoped to the calling user.
"""
import asyncio
import email
import json
import os
import re
import time
import unicodedata
from datetime import datetime, timedelta, timezone
from email.header import decode_header, make_header
from pathlib import Path

SOURCES = ('voice_drafts', 'messages', 'mail', 'message_cards', 'artifacts', 'watches', 'inquiries', 'addresses', 'chatwork', 'line', 'line_talk', 'contacts')

LOOKUP_TOOL = {
    'name': 'lookup',
    'description': (
        'ダン自身が持っているデータを読む（読み取り専用）。Pythonを書いてDBやIMAPに直接つなぐ代わりに使う。'
        'voice_drafts=声で下書きを直した時の発言・頼み・作業結果と本文変更（queryで検索、idで会話を指定）／'
        'source: messages=会話の履歴（room_id省略時はこの部屋。queryで全履歴をキーワード検索、無ければ新しい順。since/untilで期間）／'
        'mail=受信箱・送信済みのメール（mailbox: gmail, gmail2, icloud など。folder: inbox/sent。query, from_, to, since）／'
        'message_cards=外部宛メッセージの送信案カードと送信結果（status: pending/sent/discarded 等）／'
        'artifacts=登録済みの成果物と公開URL（room_id省略時は全部）／'
        'watches=見張り・続報の予約の詳細（room_id省略時はこの部屋。all_rooms=trueで全部屋）／'
        'inquiries=公開サイトのフォームに届いた問い合わせ（scope=サイトの識別子）／'
        'addresses=本人が使っているメールアドレスの一覧（どのサービスの登録に使っているか、ダンが受信箱を読めるか）。新規登録でどのアドレスを使うか本人に選んでもらう時に使う。／'
        'chatwork=本人の Chatwork に届いたメッセージを API で今読む（数秒。ブラウザで開かない）。query に相手か部屋の名前（例: 中村）を入れるとその部屋とその人の発言、省くと最近7日に動いた部屋の最新（1対1を先に）。id に Chatwork の room_id で1部屋の最新を limit 件（最大100）。送信はしない（返事は送信案カード）。／'
        'line=本人の LINE に届いたメッセージを今読む（1秒ほど。スマホの画面を開かない）。個人のLINEは Galaxy の通知（未読と通知の記録に残る分。本人が既に読んだ古い分・写真の中身は無いことがある）、公式アカウント（イツキ・VIP・ふくろうP・ポルノアンチ）は受信の記録。query に相手かトークの名前。本人の返事は入らない。／'
        'line_talk=個人LINEの1つのトークを、本人が送った返事も含めて日付・時刻つきで読む（約15秒。S24のLINEを開く。未読があれば既読を付けないため開かない）。query に相手のトークの名前。本人がもう返したか、話がどこまで進んだかはこれで確かめる（line は届いた分だけ）。／'
        'contacts=「〇〇さんから連絡来てる？」に Chatwork・メール（3つの受信箱の人からのメール、引用を除いた本文、本人が返信済みか）・LINE を並べて今読む（数秒）。query に相手の名前（省くと最近7日の全部）。'
        '本文は長いと切り詰める。id を指定すると1件を全文で返す（messages, mail, message_cards, inquiries）。'
    ),
    'input_schema': {'type': 'object', 'properties': {
        'source': {'type': 'string', 'enum': list(SOURCES)},
        'query': {'type': 'string', 'maxLength': 200, 'description': '探す言葉（messages は全履歴、mail は件名と本文）'},
        'room_id': {'type': 'string'}, 'all_rooms': {'type': 'boolean'},
        'id': {'type': 'string', 'description': '1件を全文で読む時の id（mail は一覧に出る uid）'},
        'since': {'type': 'string', 'description': 'ISO日時または日付（例 2026-09-01）'}, 'until': {'type': 'string'},
        'status': {'type': 'string'}, 'scope': {'type': 'string'},
        'mailbox': {'type': 'string'}, 'folder': {'type': 'string', 'enum': ['inbox', 'sent']},
        'from_': {'type': 'string'}, 'to': {'type': 'string'},
        'limit': {'type': 'integer', 'minimum': 1, 'maximum': 100},
    }, 'required': ['source'], 'additionalProperties': False},
}

WAIT_TOOL = {
    'name': 'wait_until',
    'description': (
        '条件が成り立つまで待って、成り立った瞬間に戻る。sleep を挟んで何度も確認する代わりに使う。'
        'url=そのURLが応答する（expect_status 既定200、text を指定すると本文に含まれるまで）／'
        'path=そのファイルやフォルダができる（stable=true で書き込みが止まるまで、min_bytes で最小サイズ）／'
        'path_gone=そのファイルが消える／port=そのポートが開く（closed=true で閉じる）。'
        'timeout_seconds 既定60・最大600。時間切れは success=false と最後に見えた状態を返す。'
    ),
    'input_schema': {'type': 'object', 'properties': {
        'url': {'type': 'string'}, 'expect_status': {'type': 'integer'}, 'text': {'type': 'string'},
        'path': {'type': 'string'}, 'stable': {'type': 'boolean'}, 'min_bytes': {'type': 'integer', 'minimum': 0},
        'path_gone': {'type': 'string'}, 'port': {'type': 'integer', 'minimum': 1, 'maximum': 65535}, 'closed': {'type': 'boolean'},
        'timeout_seconds': {'type': 'integer', 'minimum': 1, 'maximum': 600},
    }, 'additionalProperties': False},
}

CLIP = 600


def _clip(text, limit=CLIP):
    text = re.sub(r'\n{3,}', '\n\n', str(text or '')).strip()
    return text if len(text) <= limit else text[:limit]+f'…（全{len(text)}字。id 指定で全文）'


def _when(value):
    if not value:
        return None
    text = str(value).strip().replace('Z', '+00:00')
    # The database writes 5-digit fractions (…28.21366+00:00); Python 3.10 only reads 3 or 6.
    text = re.sub(r'\.(\d+)', lambda m: '.'+m.group(1)[:6].ljust(6, '0'), text, count=1)
    try:
        parsed = datetime.fromisoformat(text)
    except ValueError:
        raise ValueError(f'日時の形式が読めません: {text}（例 2026-09-01 または 2026-09-01T09:00:00+09:00）')
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone(timedelta(hours=9)))  # the user's clock
    return parsed


def _result(title, rows, note=''):
    body = '\n\n'.join(rows) if rows else '（該当なし）'
    return {'success': True, 'count': len(rows), 'output': f'{title}: {len(rows)} 件{note}\n\n{body}'}


# ---- sources ---------------------------------------------------------------

async def _messages(p, user_id, room_id):
    from app.services.chat_service import ChatService
    chat = ChatService()
    room = p.get('room_id') or room_id
    if not room:
        raise ValueError('room_id が必要です（この部屋の id が分からない実行環境）')
    limit = p.get('limit', 30)
    since, until = _when(p.get('since')), _when(p.get('until'))
    if p.get('query'):
        rows = await chat.search_messages(room, user_id, p['query'], limit=limit)
    else:
        rows = await chat.get_messages(room, user_id, limit=100 if (since or until or p.get('id')) else limit)
    out = []
    for r in rows:
        try:
            created = _when(r.get('created_at'))
        except ValueError:
            created = None  # an unreadable stamp must not hide the message
        if p.get('id') and str(r.get('id')) != p['id']:
            continue
        if (since and created and created < since) or (until and created and created > until):
            continue
        who = r.get('sender_type') or r.get('role') or '?'
        text = r.get('content') or ''
        out.append(f"[{r.get('created_at', '')[:19]}] {who} (id={r.get('id')})\n{text if p.get('id') else _clip(text)}")
    return _result(f'会話の履歴 room={room}', out[:limit], '（古い範囲は since/until か query で絞る）' if len(rows) >= 100 else '')


def _decode(value):
    try:
        return str(make_header(decode_header(value or '')))
    except Exception:
        return value or ''


def _body(message):
    parts = list(message.walk()) if message.is_multipart() else [message]
    for wanted in ('text/plain', 'text/html'):
        for part in parts:
            if part.get_content_type() == wanted and 'attachment' not in str(part.get('Content-Disposition', '')):
                raw = part.get_payload(decode=True) or b''
                text = raw.decode(part.get_content_charset() or 'utf-8', errors='replace')
                return re.sub(r'<[^>]+>', ' ', text) if wanted == 'text/html' else text
    return ''


CANDIDATES = 60   # how many server hits are opened and checked, newest first


def _norm(text):
    return unicodedata.normalize('NFKC', text or '').lower()


def _mail_row(conn, uid, box):
    _, fetched = conn.uid('fetch', uid, '(BODY.PEEK[HEADER.FIELDS (FROM TO DATE SUBJECT)] BODY.PEEK[TEXT]<0.1500>)')
    # Servers return the two requested parts in whatever order they like: tell them apart by their tag.
    header, preview = email.message_from_bytes(b''), ''
    for item in fetched:
        if not isinstance(item, tuple):
            continue
        if b'HEADER' in item[0].upper():
            header = email.message_from_bytes(item[1])
        else:
            preview = item[1].decode('utf-8', errors='replace')
    preview = _clip(re.sub(r'<[^>]+>|=\r?\n', ' ', preview), 300)
    return (f"mailbox={box} uid={uid.decode()} | {header.get('Date', '')[:31]}\nFrom: {_decode(header.get('From'))} → To: {_decode(header.get('To'))}\n"
            f"Subject: {_decode(header.get('Subject'))}\n{preview}")


def _mail_sync(p):
    from app.services.imap_email_service import PROVIDERS, connect_mailbox
    box = p.get('mailbox') or next(iter(PROVIDERS))
    conn = connect_mailbox(box)
    try:
        folder = 'INBOX'
        if p.get('folder') == 'sent':
            _, boxes = conn.list()
            sent = [b.decode(errors='replace') for b in boxes or [] if '\\Sent' in b.decode(errors='replace')]
            folder = sent[0].split(' "/" ')[-1].strip() if sent else 'Sent'
        status, _ = conn.select(folder, readonly=True)
        if status != 'OK':
            raise RuntimeError(f'{box} の {folder} を開けません')
        if p.get('id'):
            _, data = conn.uid('fetch', p['id'], '(BODY.PEEK[])')
            message = email.message_from_bytes(data[0][1])
            return [f"From: {_decode(message.get('From'))}\nTo: {_decode(message.get('To'))}\nDate: {message.get('Date')}\n"
                    f"Subject: {_decode(message.get('Subject'))}\n\n{_body(message).strip()[:20000]}"], box, folder
        criteria = []
        since = _when(p.get('since')) or (datetime.now(timezone.utc)-timedelta(days=14))
        criteria += ['SINCE', since.strftime('%d-%b-%Y')]
        if p.get('from_'): criteria += ['FROM', f'"{p["from_"]}"']
        if p.get('to'): criteria += ['TO', f'"{p["to"]}"']
        words = (p.get('query') or '').split()
        limit = p.get('limit', 15)
        if not words:
            _, data = conn.uid('search', None, *criteria)
            return [_mail_row(conn, uid, box) for uid in reversed((data[0] or b'').split()[-limit:])], box, folder
        # The longest word goes to the server as an IMAP literal ({n} CRLF bytes): written inline, non-ASCII words made
        # Gmail answer "BAD Could not parse command", so every Japanese mail search failed (2026-09-25, 「払戻」).
        conn.literal = max(words, key=len).encode('utf-8')
        _, data = conn.uid('search', 'CHARSET', 'UTF-8', *criteria, 'TEXT')
        # A server's own text search is loose (iCloud matched a made-up word, and 「スマート」 brought back ads): each
        # candidate is opened and kept only if every word really is in its subject or text.
        wanted = [_norm(w) for w in words]
        rows = []
        candidates = list(reversed((data[0] or b'').split()[-CANDIDATES:]))
        # fetched 15 at a time in one command: one by one, 60 candidates took 25 s on iCloud
        for start in range(0, len(candidates), 15):
            chunk = candidates[start:start + 15]
            _, fetched = conn.uid('fetch', b','.join(chunk).decode(), '(UID BODY.PEEK[])')
            by_uid = {}
            for item in fetched:
                if isinstance(item, tuple):
                    found = re.search(rb'UID (\d+)', item[0])
                    if found:
                        by_uid[found.group(1)] = email.message_from_bytes(item[1])
            for uid in chunk:
                message = by_uid.get(uid)
                if message is None:
                    continue
                subject, text = _decode(message.get('Subject')), re.sub(r'\s+', ' ', _body(message))
                if not all(w in _norm(subject + ' ' + text) for w in wanted):
                    continue
                at = max(0, _norm(text).find(wanted[0]) - 120)
                rows.append(f"mailbox={box} uid={uid.decode()} | {(message.get('Date') or '')[:31]}\nFrom: {_decode(message.get('From'))} → To: {_decode(message.get('To'))}\n"
                            f"Subject: {subject}\n{_clip(text[at:], 300)}")
                if len(rows) >= limit:
                    return rows, box, folder
        return rows, box, folder
    finally:
        try: conn.logout()
        except Exception: pass


async def _mail(p, user_id, room_id):
    from app.services.imap_email_service import PROVIDERS
    if p.get('mailbox') or p.get('id'):
        rows, box, folder = await asyncio.to_thread(_mail_sync, p)
        return _result(f'メール {box}/{folder}', rows, '（既定は直近14日。本文は mailbox と id=uid で全文）' if not p.get('id') else '')
    # No mailbox named: every connected mailbox at once. Only the first one was read before, so a mail in iCloud
    # (every EX reservation notice) was 「該当なし」 (2026-09-25).
    boxes = list(PROVIDERS)
    got = await asyncio.gather(*[asyncio.to_thread(_mail_sync, {**p, 'mailbox': b}) for b in boxes], return_exceptions=True)
    rows, failed = [], []
    for box, result in zip(boxes, got):
        if isinstance(result, Exception):
            failed.append(f'{box}（{str(result)[:80]}）')
        else:
            rows.extend(result[0])
    note = '（既定は直近14日。本文は mailbox と id=uid で全文）' + (f' 読めなかった受信箱: {", ".join(failed)}' if failed else '')
    return _result(f'メール 全受信箱（{", ".join(boxes)}）', rows, note)


async def _message_cards(p, user_id, room_id):
    from app.services.supabase_client import get_supabase_client
    def query():
        q = get_supabase_client().client.table('dan_proposals').select('*').eq('user_id', user_id)
        if p.get('id'): q = q.eq('id', p['id'])
        if p.get('status'): q = q.eq('status', p['status'])
        return q.order('created_at', desc=True).limit(300 if p.get('query') else p.get('limit', 15)).execute().data or []   # the words are matched below
    rows = await asyncio.to_thread(query)
    out = []
    for r in rows:
        data = r.get('action_data') or {}
        if p.get('query') and p['query'] not in json.dumps(r, ensure_ascii=False):
            continue
        body = r.get('content') or data.get('body') or data.get('message') or r.get('description') or ''
        state = ''
        if r.get('type') == 'outbound':
            from app.services import draft_thread
            state = draft_thread.age(r.get('created_at'))
            if r.get('status') == 'pending':
                state += '。pending はこのカードを送っていないという意味だけで、本人が自分で返していないという意味ではない'
                if p.get('id'):   # this one is about to be talked about or changed
                    seen = await draft_thread.look(user_id, room_id, data)
                    state += '\n' + seen['text'] if seen else ''
            state += '\n'
        out.append(f"id={r.get('id')} | {r.get('type')} | status={r.get('status')} | {str(r.get('created_at'))[:19]}\n"
                   f"宛先: {data.get('to_name') or ''} {data.get('to') or ''} ({data.get('channel') or ''}) 件名: {data.get('subject') or r.get('title') or ''}\n{state}"
                   f"{body if p.get('id') else _clip(body, 400)}")
        if len(out) >= p.get('limit', 15):
            break
    return _result('送信案カード', out)


async def _artifacts(p, user_id, room_id):
    from app.services.chat_artifact_service import ChatArtifactService
    rows = await ChatArtifactService().list(user_id, room_id=p.get('room_id'), limit=p.get('limit', 50))
    out = []
    for r in rows:
        if p.get('query') and p['query'].lower() not in json.dumps(r, ensure_ascii=False).lower():
            continue
        urls = {k: r[k] for k in ('shared_url', 'public_url', 'custom_domain', 'preview_url') if r.get(k)}
        out.append(f"id={r.get('id')} | {r.get('label') or r.get('slug')} | room={r.get('room_id')} | {str(r.get('created_at'))[:10]}\n{json.dumps(urls, ensure_ascii=False)}")
    return _result('成果物', out)


async def _watches(p, user_id, room_id):
    from app.services import followups
    rows = await asyncio.to_thread(followups.list_watches, None if p.get('all_rooms') else (p.get('room_id') or room_id))
    out = []
    for r in rows:
        spec = {k: v for k, v in (r.get('spec') or {}).items() if k != 'consecutive_errors'}
        out.append(f"id={r.get('id')} | kind={r.get('kind')} | 次回={r.get('fire_at')} | room={r.get('room_id')}\n"
                   f"{_clip(r.get('plain_note') or r.get('note'), 300)}\nspec: {json.dumps(spec, ensure_ascii=False)[:400]}")
    return _result('見張り・続報の予約', out[:p.get('limit', 50)])


async def _inquiries(p, user_id, room_id):
    from app.services.inquiry_service import InquiryService
    rows = await InquiryService().list(scope=p.get('scope'), limit=p.get('limit', 30))
    out = []
    for r in rows:
        if p.get('id') and str(r.get('id')) != p['id']:
            continue
        if p.get('query') and p['query'] not in json.dumps(r, ensure_ascii=False):
            continue
        fields = {k: v for k, v in r.items() if k not in ('id', 'scope', 'created_at', 'status') and v not in (None, '', {}, [])}
        text = json.dumps(fields, ensure_ascii=False)
        out.append(f"id={r.get('id')} | scope={r.get('scope')} | status={r.get('status')} | {str(r.get('created_at'))[:19]}\n{text if p.get('id') else _clip(text, 500)}")
    return _result('問い合わせ', out)


async def _addresses(p, user_id, room_id):
    """The owner's own mail addresses, for "which one shall I register with?". Addresses only, never a password."""
    from app.services.credentials_service import get_credentials_service
    from app.services.otp_service import get_otp_service
    service = get_credentials_service()
    used = {}
    for row in await service.list_credentials(user_id):
        name = row.get('service') or ''
        try: login = ((await service.get_credential(user_id, name)) or {}).get('id') or ''
        except Exception: login = ''
        if re.fullmatch(r'[^@\s]+@[^@\s]+\.[^@\s]+', login.strip()):
            if 'gserviceaccount' in login: continue   # a machine identity, not a mailbox
            used.setdefault(login.strip().lower(), []).append(name)
    rows = []
    for address, services in sorted(used.items(), key=lambda x: -len(x[1])):
        try: readable = await get_otp_service().has_imap_access(user_id, address)
        except Exception: readable = False
        rows.append(f"{address} — {len(services)}件の登録で使用（{', '.join(services[:6])}{' ほか' if len(services) > 6 else ''}）"
                    + (' ／ダンが受信箱を読める（確認メールやコードを自分で処理できる）' if readable else ' ／ダンは受信箱を読めない（確認メールは本人が見る必要がある）'))
    return _result('本人のメールアドレス', rows, '新規登録に使うアドレスとパスワードの決め方（自動生成して保存／本人が指定）は、必ず本人に確認する。')


async def _chatwork(p, user_id, room_id):
    """The owner's Chatwork, read through its API (chatwork_read). Read only."""
    from app.services import chatwork_read
    try:
        found = await chatwork_read.read(user_id, who=p.get('query') or '', room_id=p.get('id') or None,
                                         messages=p.get('limit') or (20 if p.get('id') else 5))
    except chatwork_read.Unavailable as exc:
        return {'success': False, 'error': str(exc)}
    return {'success': True, 'count': len(found['rooms']),
            'output': chatwork_read.spoken_digest(found, limit=12000) + chr(10) * 2 + str(found.get('note') or '')}


async def _line(p, user_id, room_id):
    """The owner's LINE: the Galaxy's notifications (personal) and the official accounts' received messages. Read only."""
    from app.services import contact_read
    found = await contact_read.line(user_id, p.get('query') or '')
    return {'success': True, 'count': len(found['personal']) + len(found['official']), 'output': contact_read.line_digest(found)}


async def _line_talk(p, user_id, room_id):
    """One personal LINE talk from the phone's screen, the owner's own messages included (draft_thread). Read only."""
    from app.services import draft_thread
    who = str(p.get('query') or '').strip()
    if not who:
        return {'success': False, 'error': 'query に相手のトークの名前が要る'}
    seen = await draft_thread.look(user_id, room_id, {'channel': 'line', 'to': who}, fresh=True)
    return {'success': seen['state'] != 'unknown', ('error' if seen['state'] == 'unknown' else 'output'): seen['text']}


async def _contacts(p, user_id, room_id):
    """Chatwork, mail and LINE side by side for 「〇〇さんから連絡来てる？」 (contact_read.everything)."""
    from app.services import contact_read
    text, ms = await contact_read.everything(user_id, who=p.get('query') or '', limit=16000)
    return {'success': True, 'output': text, 'read_ms': ms}


async def _voice_drafts(p, user_id, room_id):
    from app.services import draft_voice_history
    rows = await asyncio.to_thread(draft_voice_history.search, user_id, p.get('query', ''), p.get('id', ''),
                                   min(100, max(1, p.get('limit', 30))))
    return _result('声で下書きを直した履歴', [json.dumps(r, ensure_ascii=False) for r in rows])


async def lookup(params, user_id, room_id):
    source = params.get('source')
    handler = {'voice_drafts': _voice_drafts, 'messages': _messages, 'mail': _mail, 'message_cards': _message_cards, 'artifacts': _artifacts,
               'watches': _watches, 'inquiries': _inquiries, 'addresses': _addresses, 'chatwork': _chatwork, 'line': _line, 'line_talk': _line_talk, 'contacts': _contacts}.get(source)
    if not handler:
        return {'success': False, 'error': 'source は '+' / '.join(SOURCES)+' のいずれか'}
    try:
        return await handler(params, user_id, room_id)
    except (ValueError, RuntimeError) as exc:
        return {'success': False, 'error': str(exc)}
    except Exception as exc:
        return {'success': False, 'error': f'{source} を読めませんでした: {type(exc).__name__}: {str(exc)[:200]}'}


# ---- wait_until ------------------------------------------------------------

async def wait_until(params):
    import socket
    import httpx
    kinds = [k for k in ('url', 'path', 'path_gone', 'port') if params.get(k)]
    if len(kinds) != 1:
        return {'success': False, 'error': 'url / path / path_gone / port のどれか1つを指定'}
    timeout = params.get('timeout_seconds', 60)
    if type(timeout) != int or not 1 <= timeout <= 600:
        return {'success': False, 'error': 'timeout_seconds は 1〜600'}
    kind = kinds[0]
    if kind == 'url' and not re.match(r'^https?://', params['url']):
        return {'success': False, 'error': 'url は http(s) のみ'}
    started = time.perf_counter(); seen = ''; size = None; interval = .25

    async def check():
        nonlocal seen, size
        if kind == 'url':
            try:
                async with httpx.AsyncClient(timeout=5, follow_redirects=True) as client:
                    response = await client.get(params['url'])
                seen = f'HTTP {response.status_code}'
                return response.status_code == params.get('expect_status', 200) and (not params.get('text') or params['text'] in response.text)
            except httpx.HTTPError as exc:
                seen = type(exc).__name__
                return False
        if kind == 'port':
            with socket.socket() as s:
                s.settimeout(1)
                opened = s.connect_ex(('127.0.0.1', params['port'])) == 0
            seen = 'open' if opened else 'closed'
            return opened != bool(params.get('closed'))
        target = Path(os.path.expandvars(os.path.expanduser(params[kind])))
        if kind == 'path_gone':
            seen = 'exists' if target.exists() else 'gone'
            return not target.exists()
        if not target.exists():
            seen = 'missing'
            return False
        now = target.stat().st_size if target.is_file() else 0
        seen = f'{now} bytes'
        if now < params.get('min_bytes', 0):
            size = now
            return False
        if params.get('stable') and target.is_file():
            steady = size == now
            size = now
            return steady
        return True

    while True:
        if await check():
            return {'success': True, 'output': f'条件成立（{seen}）。待ち時間 {time.perf_counter()-started:.1f}秒'}
        if time.perf_counter()-started >= timeout:
            return {'success': False, 'error': f'{timeout}秒待っても成立しませんでした。最後の状態: {seen}'}
        await asyncio.sleep(interval)
        interval = min(interval*1.5, 2.0)
