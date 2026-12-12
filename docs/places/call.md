---
place: call
name: 部屋を選ばない通話
open: /call
ready: 'main[aria-label="ダンとの通話"] button'
reach: ダンに電話する
watches:
  - frontend/src/app/call/page.tsx
  - frontend/src/components/voice/call-work.tsx
  - frontend/src/components/voice/call-direct.tsx
speak: |
  - やることの一覧で通話中と通話後に案件ごとの状態、確認待ち、成果を見られる。
  - 通話の資料には、面談一覧や購入一覧の行、動画の映像と字幕が番号付きで出る。選択した番号を声で指定できる。
fingerprint: 96ee482f244c3c3f
described: cc1b40003d315781
---
# 通話画面
発信しない確認は scripts/check_call_plain.py の模擬接続を使う。通話中の表示領域は 687×492 でも操作できること。

## 中にある物
- やることの右に「通話の資料」がある。表は行番号と列名、動画は再生位置と映像・字幕の番号を表示する。クリックした行やクリップも選択できる。

## 行き方（みきさんから見て）
- 「ダンに電話する」から「面談一覧を見せて」「スヤさんの3本目を見せて」と話す。

## 道具で動かす
- scripts/check_call_direct.py で接続先を置き換え、行の絞り込み、編集用の複製への保存、再生位置、映像の分割と字幕の変更を確認する。

## 落とし穴
- 確定連絡日の空欄は管理表で記録のない行。送信先の履歴とは区別する。日時と参加リンクを変えると共有表にも反映されるので、画面で相手と変更内容を確認してから保存する。

<!-- place_map:auto:start -->
## コードから（自動）

`python scripts/place_map.py stamp call` が書き直す。手で直さない。

- 見張るファイル: `frontend/src/app/call/page.tsx`, `frontend/src/components/voice/call-direct.tsx`, `frontend/src/components/voice/call-work.tsx`
- ラベル: 「ダンとの通話」、「再生位置」、「やること」、「閉じる」、「通話の資料」
- ボタンの字: 「この内容で承認する」

<!-- place_map:files {"frontend/src/app/call/page.tsx": "0ab18b4dd1", "frontend/src/components/voice/call-direct.tsx": "a45d47ae1d", "frontend/src/components/voice/call-work.tsx": "ecf287fead"} -->
<!-- place_map:auto:end -->
