"""Small stable HTTP/WebSocket entrance. In-flight streams keep their target.

Ports 9100 (Core) and 8100 (Sandbox) allow installation beside legacy Dan without
terminating its calls, jobs or browser. Internal browser/event service remains at
9000; release workers never run the shared pollers or own browser processes.
"""
import asyncio
import json
import re
from contextlib import asynccontextmanager
from http.cookiejar import CookieJar, DefaultCookiePolicy

import httpx
import anyio
from fastapi import FastAPI, Request, WebSocket
from starlette.responses import StreamingResponse, JSONResponse
from app.core import generations as G
from app.core import generation_retirement as retirement

HOP = {'connection', 'keep-alive', 'proxy-authenticate', 'proxy-authorization',
       'te', 'trailer', 'transfer-encoding', 'upgrade', 'host'}
SERVICE_PATHS = ('/internal/', '/api/v1/chat/internal/', '/api/v1/chat/feed')
FEED_SOCKETS = ('api/v1/collab/ws/',)   # WebSockets a tab keeps open and opens again by itself (useCollab*)


def upstream_client(**options):
    # One client serves every visitor, so it must never keep cookies: httpx would store one
    # visitor's Set-Cookie (their login) and send it with the next request that has no Cookie.
    jar = CookieJar(DefaultCookiePolicy(allowed_domains=[]))
    return httpx.AsyncClient(timeout=httpx.Timeout(None, connect=10, pool=5), trust_env=False,
                             cookies=jar, **options)


@asynccontextmanager
async def lifespan(app):
    stop, changed = retirement.start()
    app.state.retire_changed = changed
    from app.core import code_follow
    stop_following = code_follow.start()
    # Notification feeds stay open for the lifetime of a tab. They must not
    # consume the slots needed to send messages, cancel work, or check health.
    async with upstream_client() as client, upstream_client() as feed_client:
        app.state.client = client
        app.state.feed_client = feed_client
        try: yield
        finally: stop(); stop_following()


class ProxyResponse(StreamingResponse):
    """Own cleanup even when the visitor disconnects before iteration starts."""

    def __init__(self, content, *, cleanup, **kwargs):
        super().__init__(content, **kwargs)
        self.cleanup = cleanup

    async def __call__(self, scope, receive, send):
        try:
            await super().__call__(scope, receive, send)
        finally:
            # Starlette cancels its streaming task when the visitor leaves.
            # Closing inside that cancelled generator can itself be cancelled.
            with anyio.CancelScope(shield=True):
                await self.cleanup()


app = FastAPI(lifespan=lifespan)


def destination(scope, path, payload=None):
    role = 'sandbox' if scope['server'][1] == 8100 else 'core'
    if role == 'core' and any(path.startswith(p) for p in SERVICE_PATHS):
        return 9000
    payload = payload if isinstance(payload, dict) else {}
    room = payload.get('room_id') or payload.get('session_id')
    match = re.search(r'/dan/sessions/([^/]+)', path)
    if match: room = match.group(1)
    session = payload.get('session_id') if '/live/backend/' in path else None
    if '/stage/' in path:
        room = path.rsplit('/', 1)[-1]
    if session and not G.owner('call', session):
        # A call no release holds any more (it ended, or its pin lapsed) is answered by the room's or the active
        # release. It used to go to the legacy 8000, the oldest code running (2026-12-21).
        session = None
    port = G.target(role, room, session)
    if role == 'sandbox' and not path.startswith('/api/v1/voicelog/'):
        release = G.read('active') or {}
        paths = release.get('sandbox_routes')
        if paths is not None and path not in ('/health', '/openapi.json'):
            def matches(pattern):
                pattern = re.sub(r'\{[^}]+\}', '__PARAM__', pattern)
                return re.fullmatch(re.escape(pattern).replace('__PARAM__', '[^/]+'), path) is not None
            if not any(matches(pattern) for pattern in paths): return 8000
    return port


@app.api_route('/{path:path}', methods=['GET', 'POST', 'PUT', 'PATCH', 'DELETE', 'OPTIONS', 'HEAD'])
async def proxy(request: Request, path: str):
    path = '/' + path
    if path == '/_gateway/health':
        return {'ready': True, 'active': G.read('active')}
    body = None
    payload = dict(request.query_params)
    # Only small conversation/control JSON needs affinity. File uploads stream.
    if request.method == 'POST' and (path.startswith('/api/v1/chat/dan/') or '/live/' in path):
        body = await request.body()
        try:
            payload = json.loads(body)
        except (ValueError, UnicodeError):
            pass
    room = (payload or {}).get('session_id') or (payload or {}).get('room_id')
    match = re.search(r'/dan/sessions/([^/]+)', path)
    if match: room = match.group(1)
    reservation = None
    legacy = await asyncio.to_thread(G.legacy_room_alive, room) if '/chat/dan/' in path else False
    if not legacy and path == '/api/v1/chat/dan/messages/stream':
        reservation = await asyncio.to_thread(G.reserve_room, room)
    port = 9000 if legacy else (reservation[0]['core'] if reservation else destination(request.scope, path, payload))
    url = f'http://127.0.0.1:{port}{path}'
    if request.url.query:
        url += '?' + request.url.query
    headers = [(k, v) for k, v in request.headers.items() if k.lower() not in HOP]
    client = (request.app.state.feed_client if path == '/api/v1/chat/feed'
              else request.app.state.client)
    req = client.build_request(request.method, url, headers=headers,
                               content=body if body is not None else request.stream())
    retirement.enter(port)
    response = None
    async def cleanup():
        try:
            if response is not None:
                await response.aclose()
        finally:
            retirement.leave(port)
            if hasattr(request.app.state, 'retire_changed'):
                request.app.state.retire_changed()
            if reservation:
                G.release_room(room, reservation[1])

    try:
        response = await client.send(req, stream=True)
    except BaseException as error:
        # ClientDisconnect and cancellation are not httpx.HTTPError. They must
        # release the generation reference too, without retrying a write.
        with anyio.CancelScope(shield=True):
            await cleanup()
        if not isinstance(error, httpx.HTTPError):
            raise
        return JSONResponse({'detail': '接続先に応答がありません。操作の受付状況を確認してください。'}, status_code=502)

    # A GET that streams events is a tab's feed: it stays open as long as the tab, and a release still serving it
    # cannot retire. Such feeds are closed when their release has nothing else to do; the tab opens it again and
    # reaches the active release (EventSource reconnects by itself).
    feed_closed = asyncio.Event()
    if request.method == 'GET' and 'text/event-stream' in response.headers.get('content-type', ''):
        forget = retirement.feed(port, feed_closed.set)
        previous_cleanup = cleanup
        async def cleanup():
            forget()
            await previous_cleanup()

    async def contents():
        chunks = response.aiter_raw().__aiter__()
        closed = asyncio.create_task(feed_closed.wait())
        try:
            while True:
                nxt = asyncio.ensure_future(chunks.__anext__())
                done, _ = await asyncio.wait({nxt, closed}, return_when=asyncio.FIRST_COMPLETED)
                if nxt not in done:
                    nxt.cancel()
                    return
                try:
                    chunk = nxt.result()
                except StopAsyncIteration:
                    return
                yield chunk
        finally:
            closed.cancel()

    result = ProxyResponse(contents(), cleanup=cleanup, status_code=response.status_code)
    result.raw_headers = [(k, v) for k, v in response.headers.raw if k.decode().lower() not in HOP]
    return result


@app.websocket('/{path:path}')
async def websocket_proxy(socket: WebSocket, path: str):
    import websockets
    port = destination(socket.scope, '/' + path)
    suffix = ('?' + socket.url.query) if socket.url.query else ''
    headers = [(k, v) for k, v in socket.headers.items()
               if k.lower() not in HOP and not k.lower().startswith('sec-websocket-')]
    retirement.enter(port)
    try:
        async with websockets.connect(f'ws://127.0.0.1:{port}/{path}{suffix}', additional_headers=headers,
                                       subprotocols=socket.scope.get('subprotocols') or None, max_size=None, proxy=None) as upstream:
            await socket.accept(subprotocol=upstream.subprotocol)
            async def to_upstream():
                while True:
                    item = await socket.receive()
                    if item['type'] == 'websocket.disconnect':
                        return
                    await upstream.send(item.get('text') if item.get('text') is not None else item['bytes'])
            async def to_client():
                async for item in upstream:
                    if isinstance(item, bytes): await socket.send_bytes(item)
                    else: await socket.send_text(item)
            closed = asyncio.Event()
            # Only the tabs' notification sockets are feeds; a voice or meeting socket is a session and is never closed.
            forget = retirement.feed(port, closed.set) if path.startswith(FEED_SOCKETS) else (lambda: None)
            tasks = [asyncio.create_task(to_upstream()), asyncio.create_task(to_client()), asyncio.create_task(closed.wait())]
            try:
                await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
            finally:
                forget()
                for task in tasks: task.cancel()
                await asyncio.gather(*tasks, return_exceptions=True)
            if closed.is_set() and socket.application_state.name != 'DISCONNECTED':
                await socket.close(code=1012)   # "service restart": the tab connects again, to the active release
    except Exception:
        if socket.application_state.name != 'DISCONNECTED':
            await socket.close(code=1011)
    finally:
        retirement.leave(port)
        if hasattr(socket.app.state, 'retire_changed'): socket.app.state.retire_changed()
