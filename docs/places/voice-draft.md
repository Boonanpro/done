---
place: voice-draft
name: 声で下書きを直す画面
open: /voice-draft
ready: 'main h1'
reach: チャットの「声で下書きを直す」のリンク、または送信案カードの「声で直す」。スマホのアプリではアプリの中で開く
watches:
  - frontend/src/app/voice-draft/page.tsx
  - frontend/src/components/voice/draft-voice-controls.tsx
  - frontend/src/components/voice/stage-message-editor.tsx
speak: |
  - 「声で下書きを直す」には未送信の送信案が並ぶ。送信案カードの「声で直す」から開くと、そのカードの本文と添付が出る。
  - 「Live 1.1 で話す」「Gemini 4 Live で話す」で、部屋のダンに調査・資料・編集を頼める。「会話履歴」で発言と作業結果を読む。送信は本人がカードで確定する。
fingerprint: 946908349f314158
described: fc37e4ea7db88e1a
last_review: "2026-12-10 説明は変えない: 履歴には変更前後の本文も表示する。開く場所は同じ。"
---
# 声で下書きを直す画面

送信案を選ぶと、本文を手で編集したり、声で部屋のダンに作業を頼んだりできる。

## 中にある物

- 「マイクを確認」で、声が届くか確かめる。
- 「本文を編集」には今の送信案が入る。添付を押すと資料が開く。
- 「Live 1.1 で話す」「Gemini 4 Live で話す」で通話を始める。
- 「会話履歴」にこの送信案についての発言・頼み・変更・結果が時刻付きで並ぶ。

## 行き方

送信案カードの「声で直す」か「声で下書きを直す」のリンクを開く。チャットの電話ボタンで通常の通話を始められる。Gemini で部屋に頼むときは、チャットの「＋」から「Gemini 4 Live で通話」を選ぶ。Android アプリでは電話ボタンを長押しして選ぶ。

## 道具で動かす

自分の未送信のカードを選び、通話で頼んだ後、同じカードの本文と添付を読み返す。

<!-- place_map:auto:start -->
## コードから（自動）

`python scripts/place_map.py stamp voice-draft` が書き直す。手で直さない。

- 見張るファイル: `frontend/src/app/voice-draft/page.tsx`, `frontend/src/components/voice/draft-voice-controls.tsx`, `frontend/src/components/voice/stage-message-editor.tsx`
- ラベル: 「送信案の本文」
- 見出し: 「声で下書きを直す」、「この部屋で通話」

<!-- place_map:files {"frontend/src/app/voice-draft/page.tsx": "c91ee96487", "frontend/src/components/voice/draft-voice-controls.tsx": "afe26724dc", "frontend/src/components/voice/stage-message-editor.tsx": "de8f01741f"} -->
<!-- place_map:auto:end -->
