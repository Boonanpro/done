export type DraftVoice = 'live' | 'gemini';
export const draftVoiceNames = { live: 'Live 1.1', gemini: 'Gemini 4 Live' };

export function editDraft(name: string, args: Record<string, unknown>, body: string, change: (body: string) => void) {
  if (name === 'read_draft') return { body };
  if (name !== 'replace_text') return { error: 'この操作は使えません' };
  const { before, after } = args;
  if (typeof before !== 'string' || typeof after !== 'string'
      || (!before && body) || !body.includes(before) || body.indexOf(before) !== body.lastIndexOf(before)) {
    return { error: '本文を読み直し、変更する一か所の原文を指定してください' };
  }
  const start = body.indexOf(before);
  const next = body.slice(0, start) + after + body.slice(start + before.length);
  if (!next.trim() || next.length > 32000) return { error: '空の本文または長すぎる本文には変更できません' };
  change(next);
  return { changed: true, body: next };
}
