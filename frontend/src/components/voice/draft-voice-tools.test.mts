import assert from 'node:assert/strict';
import { test } from 'node:test';
import { editDraft } from './draft-voice-tools.ts';

test('both speech editors change only the quoted words in the current body', () => {
  let body = 'ご確認ありがとうございます。\n木曜日の午後に伺います。';
  const change = (next: string) => { body = next; };
  assert.deepEqual(editDraft('read_draft', {}, body, change), {body});
  editDraft('replace_text', {before: '木曜日の午後', after: '金曜日の午前'}, body, change);
  assert.equal(body, 'ご確認ありがとうございます。\n金曜日の午前に伺います。');
  editDraft('replace_text', {before: '木曜日の午後', after: '土曜日'}, body, change);
  assert.equal(body, 'ご確認ありがとうございます。\n金曜日の午前に伺います。');
});

test('ambiguous replacements, empty drafts and delivery cannot change the body', () => {
  const body = '確認と確認';
  const never = () => assert.fail('unexpected edit');
  for (const [name, args] of [
    ['replace_text', {before: '確認', after: '承認'}],
    ['replace_text', {before: body, after: ''}],
    ['send_message', {}],
  ] as const) {
    assert.ok(editDraft(name, args, body, never).error);
  }
});
