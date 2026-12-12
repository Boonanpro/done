"""Carry a worker's actual browser view into its owner's active call."""
import asyncio
import os
import re
import time

HOLD_S = 12.0   # a page put on the screen (show_page) stays at least this long before the work's browser comes back


async def observe(job_id, tool, arguments, result=None):
    from app.services import command_job_state as state
    from app.services.voice_external_screen import NO_SCREEN
    if tool == 'compose_message' and arguments.get('action') == 'propose':
        # A screenshot of an editor cannot be tapped. Deliver the real saved card.
        pid = (result or {}).get('proposal_id')
        if not (result or {}).get('success') or not pid:
            return
        try:
            from app.services.outbound_message_service import OutboundMessageService
            job = state.read(job_id)
            row = await asyncio.to_thread(OutboundMessageService().get, pid, job['user_id'])
            if not row or row.get('source_room_id') != job['origin_room_id']:
                return
            def draft(s):
                if s['state'] not in state.TERMINAL:
                    s['proposal_preview'] = {'row': row, 'at': state.now()}
            state.change(job_id, draft)
        except Exception:
            pass  # A display problem must not retry or duplicate a draft.
        return
    if tool not in {'browser', 'browser_plan', 'browser_flow'} or arguments.get('action') in NO_SCREEN:
        return
    # Ask the executor used by this very operation, never a second browser.
    from app.tools.browser import _send_executor_command
    try:
        url = await asyncio.to_thread(_send_executor_command, 'voice_stream_url')
        room = os.environ.get('DAN_BROWSER_ROOM', '')
        if not url or not room:
            return
        def update(s):
            if s['state'] not in state.TERMINAL:
                s['screen'] = {'url': url, 'browser_room': room, 'at': state.now()}
        state.change(job_id, update)
    except Exception:
        # Display failure must never cause the underlying operation to be retried.
        pass


def result_links(text):
    """Read named links and attachments in the same formats as the owner's chat."""
    pattern = re.compile(
        r'\[([^\]\n]{1,160})\]\(([^\s()]+)\)'
        r'|\[添付(?:動画|ファイル):\s*([^\]\n(]{1,160})\s*\(([^\s()]+)\)\]'
        r'|\[添付画像:\s*([^\s\]]+)\]'
        r'|(?:^|\s)(?:https://dan\.paina\.info)?(/api/v1/files/[A-Za-z0-9_-][A-Za-z0-9._-]*\.(?:mp4|webm|mov|jpg|jpeg|png|webp|pdf))(?=\s|$)'
    )
    for match in pattern.finditer(text or ''):
        label, url, filename, file_url, image, bare = match.groups()
        if bare:
            yield ('動画' if bare.endswith(('.mp4','.webm','.mov')) else '資料'), bare
        else:
            yield (label or filename or '画像').strip(), url or file_url or image


class Follower:
    def __init__(self, stage, user_id, room_id, connected_at):
        self.stage = stage
        self.user_id, self.room_id, self.connected_at = user_id, room_id, connected_at
        self.version = stage.version
        self.seen = None
        self.seen_proposal = None
        self.delivered = set()

    def collect_results(self, jobs):
        from app.services.voice_stage import frame_path
        stage = self.stage
        added = []
        for job in reversed(jobs):
            if (not job.get('from_call') or job.get('state') != 'completed'
                    or job.get('user_id') != self.user_id or job.get('origin_room_id') != self.room_id
                    or job.get('created_at', '') < self.connected_at
                    or (job.get('draft_context') or {}).get('session', stage.session_id) != stage.session_id):
                continue
            revision = (job['id'], job.get('updated_at'))
            if revision in self.delivered:
                continue
            self.delivered.add(revision)
            for label, url in result_links(job.get('result')):
                path = frame_path(url)
                if not path and re.fullmatch(r'https://[A-Za-z0-9.-]+(?::[0-9]+)?/[^\s"<>\\]*', url):
                    path = url
                if path and not any(row['path'] == path for row in stage.results):
                    row = {'path':path, 'label':label}
                    stage.results.append(row)
                    added.append(row)
        if added:
            del stage.results[:-60]
            primary = next((item for item in added if item['path'].startswith('/')), None)
            if primary and stage._live() in ('', 'external') and not getattr(getattr(stage,'dialogue',None),'work_board',False):
                stage._apply(primary['label'], frame=primary['path'])
            else:
                stage.version += 1
                stage.write()
            self.version = stage.version

    def update(self, jobs):
        from app.services.voice_stage import safe_image
        stage = self.stage
        if stage.user_id != self.user_id:
            return
        self.collect_results(jobs)
        routed = not getattr(stage, 'listening', True)
        previews = [j for j in jobs if j.get('user_id') == self.user_id
                    and j.get('origin_room_id') == self.room_id
                    and j.get('state') in {'running', 'awaiting_confirmation', 'completed'}
                    and (j.get('proposal_preview') or {}).get('at', '') >= self.connected_at]
        if previews:
            preview = max(previews, key=lambda j: j['proposal_preview']['at'])['proposal_preview']
            row = preview.get('row') or {}
            key = (row.get('id'), preview['at'])
            if row.get('user_id') == self.user_id and row.get('source_room_id') == self.room_id and key != self.seen_proposal:
                self.seen_proposal = key
                stage._put_card(row)
                self.version = stage.version
                return
        if getattr(getattr(stage, 'dialogue', None), 'work_board', False):
            return  # Explicit results only. A worker's navigation is private.
        if self.seen_proposal and (getattr(stage, 'card', None) or {}).get('proposal_id') == self.seen_proposal[0]:
            return  # Browsing to inspect the draft must not replace its touchable card with a picture.
        if stage.version != self.version and not routed:
            if self.seen or any(getattr(stage, field, None) for field in ('image','frame','program','html','card','doc','media','cue')):
                return  # A newer visible scene wins; an initial caption is not a scene.
            self.version = stage.version
        candidates = [j for j in jobs if j.get('user_id') == self.user_id
                      and j.get('origin_room_id') == self.room_id
                      and j.get('state') in {'running', 'awaiting_confirmation', 'completed'}
                      and (j.get('screen') or {}).get('at', '') >= self.connected_at]
        if not candidates:
            return
        current_job = getattr(stage, '_external_job_id', None)
        if current_job:
            candidates = [job for job in candidates if job['id'] == current_job]
            if not candidates:
                return
        job = max(candidates, key=lambda j: j['screen']['at'])
        screen = job['screen']
        key = (job['id'], screen['at'])
        if key == self.seen:
            return
        url = safe_image(screen.get('url'))
        room = screen.get('browser_room')
        if not url or not room or room != job.get('browser_room'):
            return
        if routed and stage.image != url:
            # With Jev routing the call (voice_router) the work's browser comes back each time the work moves on, so the
            # screen follows chat Dan from page to page (owner, 2026-11-05: 「ポンポン画面を切り替えてほしい」). What the
            # owner is working on (a draft, a document, a picture) and a page shown in the last seconds stay.
            if stage._live() in ('card', 'doc', 'media', 'frame') or time.monotonic() - getattr(stage, '_last_replace', -1e9) < HOLD_S:
                return
        self.seen = key
        if stage.image != url:
            stage._apply('ブラウザの画面', image=url)
        stage._external_source = 'browser'
        stage._external_image = url
        stage._external_browser_room = room
        stage._external_job_id = job['id']
        self.version = stage.version
