"""Heavy making asked for by voice (pages, videos, documents, code): the work runs as a parallel job of the room on chat
Dan's harness — Claude Code (Opus, the default; or Fable) or Codex (GPT-6) — with the room's conversation, memory and
brief (parallel_job_runner / command_job_runner). The call follows it like any other job: the call screen's status line, 「どうなってる？」 (job_status), a change or a stop (steer_job), and the
result spoken in the call.

Why (2026-09-30): the worker that did work asked for by voice was DeepSeek Flash with a short brief, so a voice request to
make or fix something could not be done the way chat does it.
Why parallel (2026-10-08): it used to run as a turn of the room itself and waited (up to 5 minutes) for the room's chat to
be free, then held the room. Now it branches off the room's conversation and the chat stays free.
"""
import re

from app.services import command_job_state as state
from app.services import prompt_store

# ORIGIN_NOTE: the text is ~/.dan/workspace/prompts/call/make-origin-note.md (seed app/prompts/seed/), read at each use (prompt_store).


def words(task):
    """The owner's request as said, without the job's internal notes."""
    from app.services.voice_parts import VOICE_TASK
    return task.replace(VOICE_TASK, '').split('\n参考の直前会話（')[0].removeprefix('今回のユーザー発言（原文）:\n').strip()


# Words that make a request about a message or its draft card. Only then does the work get the rules for draft cards
# (work/open-draft, ~1,900 characters): on 12/17 a salon booking asked on a call got them as well, as every call's work
# had since the draft context was given to all of them.
DRAFT_WORDS = re.compile(r'送信案|下書き|文面|返信|返事を|メール|LINE|ライン|DM|メッセージ|チャットワーク|Chatwork|送っ|送る|送信|宛|カード|添付|追記|書き足')


def about_draft(context, said):
    """Whether a call's work is about a draft: a card is open on the call's screen, or the owner's words are about one."""
    return bool((context or {}).get('proposal') or DRAFT_WORDS.search(said or ''))


async def note_request(row):
    """Give a job asked for on a call its voice note. Returns the job state. Nothing is written in the room's chat: the
    job is in the room's list of parallel work, and the call's own words are the call's. 「📞 通話からの依頼: …」 was
    written as the owner's message, and it was a backend's rewritten instruction with its notes (11/6 21:34) or a reply
    that was no request (「はい、押したよ」, 11/7 12:25). A person taking a request on the phone writes no such line."""
    job_id = row['id']
    s = state.read(job_id)
    asked = words(s['task'])
    from app.services.voice_router import TRANSCRIPT
    said = asked.split(TRANSCRIPT)[0].strip()
    if s.get('draft_context') and about_draft(s['draft_context'], said):
        from app.services.draft_voice_work import context_note
        asked += '\n\n' + context_note(s['draft_context'])
    return state.change(job_id, lambda x: x.update(voice_noted=True, origin_note=_PROMPTS['ORIGIN_NOTE'](), task=asked,
                                                   title=x.get('title') or said[:58]))


_PROMPTS = {
    'ORIGIN_NOTE': lambda: '\n\n' + prompt_store.text('call/make-origin-note'),
}


def __getattr__(name):
    """The sentences moved to prompts/ (2026-11-17), read when used so a change on the /prompts screen works at once."""
    if name in _PROMPTS: return _PROMPTS[name]()
    raise AttributeError(name)
