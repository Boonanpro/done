---
place: voice-draft
name: 声で下書きを直す画面
open: /voice-draft
ready: 'textarea[aria-label$="の練習用下書き"]'
reach: チャットの「声で下書きを直す」のリンク、または送信案カードの「声で直す」。スマホのアプリではアプリの中で開く
watches:
  - frontend/src/app/voice-draft/page.tsx
  - frontend/src/components/voice/draft-voice-controls.tsx
  - frontend/src/components/voice/draft-voice-tools.ts
speak: |
  - 同じ練習用の文面を、Live 1.1 と Gemini 4 Live のどちらでも声で直せる。スマホでは上下に並び、画面ごと下までスクロールできる。
  - 送信案から開くと、その送信案の本文を声で直す。直した本文は下書きに残るだけで、送るのは本人が送信を押した時。
fingerprint: a67a07b2b2fbaa0b
described: 30c14c71c7096b02
---
# 声で下書きを直す画面

みきさんが文面を声で直す画面。練習用の文面で2つの音声モデルを比べるか、送信案の本文をそのまま声で直す。

## 中にある物

- 「マイクを確認」：声がマイクに届くかを先に確かめる。
- 「Live 1.1」と「Gemini 4 Live」の2つの枠：練習用の文面と「〜で話す」ボタン。片方の音声を終えると、もう片方も試せる。
- 送信案から開いた時（?proposal=…）は、その送信案の本文の欄だけが出る。

## 行き方（みきさんから見て）

チャットに出る「声で下書きを直す」のリンクを押す。送信案カードの「声で直す」からも開く。

## 道具で動かす

- 前提: テスト用アカウントで /voice-draft を開く。
- 下までスクロールする → 「Gemini 4 Live で話す」が見える。

<!-- place_map:auto:start -->
## コードから（自動）

`python scripts/place_map.py stamp voice-draft` が書き直す。手で直さない。

- 見張るファイル: `frontend/src/app/voice-draft/page.tsx`, `frontend/src/components/voice/draft-voice-controls.tsx`, `frontend/src/components/voice/draft-voice-tools.ts`
- 見出し: 「声で下書きを直す」

<!-- place_map:files {"frontend/src/app/voice-draft/page.tsx": "e2e6adc3c1", "frontend/src/components/voice/draft-voice-controls.tsx": "1b682b3ee3", "frontend/src/components/voice/draft-voice-tools.ts": "82e6ffac20"} -->
<!-- place_map:auto:end -->
