---
place: call
name: 部屋を選ばない通話
open: /call
ready: 'main[aria-label="ダンとの通話"] button'
reach: ダンに電話する
watches:
  - frontend/src/app/call/page.tsx
  - frontend/src/components/prompts/call-map.tsx
  - frontend/src/app/call/call.module.css
  - frontend/src/components/voice/voice-session.tsx
  - frontend/src/components/video-review/use-call-editor.ts
  - frontend/src/components/voice/call-direct.tsx
speak: |
  - 通話前と終了後は黒い画面の中央に「ダンに電話する」だけがある。通話中は右上の「通話を終了」と、頼んだ実物だけが出る。
  - 「今の流れ見せて」「指示文出して」で指示文の地図が開く。「最新の発言を追う」から以前の発言を選べる。箱を押すとその発言で止まり、「そこどうなってんの」で説明を聞ける。「1本道と比べる」で過去の比較、「構成図全体」でほかの指示文も開ける。
  - 動画は画面の上端から下端まで制作エディターで開き、右上の赤い受話器で通話を終了できる。クリックしたクリップや再生位置を声で指定できる。表は行番号で選ぶ。
fingerprint: 0798e896a511d4ca
described: c76cff3ac6fba294
last_review: "2026-12-12 説明は変えない: 声で移動した時、指定した秒に合わせる"
---
# 通話画面
発信しない確認は scripts/check_call_plain.py の模擬接続を使う。通話中の表示領域は 687×492 でも操作できること。

## 中にある物
- 「通話の資料」は今の通話で見せる物が来た時に使う。表、送信案、動画エディターなどを表示する。過去の仕事一覧や完了の札は出さない。

## 行き方（みきさんから見て）
- 「ダンに電話する」から「面談一覧を見せて」「スヤさんの3本目を見せて」と話す。

## 道具で動かす
- scripts/check_call_map.py で音声をつながず、通話画面の実際の指示文と過去の記録を照合する。
- scripts/check_call_direct.py で接続先を置き換え、行の絞り込み、編集用の複製への保存、再生位置、映像の分割と字幕の変更を確認する。

## 通話画面を変える時

先に `~/.dan/workspace/dev-lead/call-ui-requests.jsonl` で、本人が通話中に希望した表示の原文を読む。通話開始時刻と部屋から必要な前後の会話を確かめる。本人が希望した場面に合わせて作る。通話での希望がまだなければファイルは空か未作成。

## 落とし穴
- 確定連絡日の空欄は管理表で記録のない行。送信先の履歴とは区別する。日時と参加リンクを変えると共有表にも反映されるので、画面で相手と変更内容を確認してから保存する。

<!-- place_map:auto:start -->
## コードから（自動）

`python scripts/place_map.py stamp call` が書き直す。手で直さない。

- 見張るファイル: `frontend/src/app/call/call.module.css`, `frontend/src/app/call/page.tsx`, `frontend/src/components/prompts/call-map.tsx`, `frontend/src/components/video-review/use-call-editor.ts`, `frontend/src/components/voice/call-direct.tsx`, `frontend/src/components/voice/voice-session.tsx`
- ラベル: 「ダンとの通話」、「表示する発言」、「指示文の地図」、「音声モードを閉じる」、「通話の資料」

<!-- place_map:files {"frontend/src/app/call/call.module.css": "0264fb144e", "frontend/src/app/call/page.tsx": "8b4750d130", "frontend/src/components/prompts/call-map.tsx": "7e442d7d43", "frontend/src/components/video-review/use-call-editor.ts": "8522739ded", "frontend/src/components/voice/call-direct.tsx": "581a26aaeb", "frontend/src/components/voice/voice-session.tsx": "f130e9ba54"} -->
<!-- place_map:auto:end -->
