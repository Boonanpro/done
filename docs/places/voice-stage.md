---
place: voice-stage
name: 通話中の画面
open: /voice-stage
ready: '[data-stage-card]'
reach: スマホの通話画面、またはPCの通話パネル。電話を発信しない確認は scripts/check_voice_common_controls.py で通話画面の通信だけを試験用に差し替える
watches:
  - frontend/src/components/voice/voice-stage.tsx
  - frontend/src/components/voice/stage-message-editor.tsx
  - frontend/src/app/voice-stage/page.tsx
  - frontend/src/components/artifacts/voice-controls.ts
  - frontend/src/components/artifacts/voice-controls-runtime.tsx
  - frontend/src/app/artifacts/layout.tsx
speak: |
  - 通話中は、成果物の本物の画面、番号や選択肢の大きな札、説明の図が出る。
  - 成果物の操作先を声で指定すると、画面のボタンや欄を光らせて操作する。送信などは読み上げと本人の承認を待つ。
  - 外のブラウザやスマホは操作中の実画面を連続表示する。ブラウザは通話画面の幅に合わせて並び直す。映像を指で押す操作には未対応。
fingerprint: 5a11de2a666de263
described: 139dfc6aee429ee6
last_review: "2026-12-13 説明は変えない: 会話の流れのボタンは部屋を選ばない通話だけに表示し、従来の通話パネルとアプリの資料表示は同じ"
---
# 通話中の画面

## 中にある物
- 部屋を選ばない通話でサムネを1枚大きく出している時は、上に「一覧に戻る」が出る。
- 部屋を選ばない通話では、番号付きの表や通常の制作エディターを「通話の資料」に表示する。送信案の表示に戻ったら表や動画への操作は止まる。

- 「手描きボード」は通話中に開く。ボードを閉じると、通話を続けたまま元の画面に戻る。

- 送信案の本文をその場で直接編集し、「保存」で同じ送信案に反映する。保存失敗時も入力は残り、再試行できる。開き直すと保存済みの本文を表示する。送信の操作は含まない。

- 本物の成果物。画面上の名前のあるボタン、リンク、入力欄、選択欄を共通の仕組みで操作する。
- 番号・日時・金額・短い選択肢の札。数字を大きく表示し、次にすることは1つに絞る。
- 説明の図（大きな数字・比べる表・手順・推移・場所の配置の絵）。操作中の本物の画面を自動の図で置き換えない。箱と矢印の図（Flow）は 2026-11-15 から出さない（Flow の場面は届く前に落とす）。
- 本物の中身の部品（地図とピン・写真の札・ページの切り抜き・出どころ・動画のコマ）。調べ役が答えると同時に出す。ピン・札・コマを押すと通話のダンに「画面で押した」として届く（POST /api/v1/voicelog/stage/<部屋>/touch）。
- 外の画面。ダンのブラウザ、スマホが実際に見ている画面を表示する。本人の部屋の権限で読み、公開添付にはしない。ブラウザは表示先の幅・高さに合わせてページを並び直し、スクロール中も連続表示する。

## 行き方（みきさんから見て）

スマホ・PCからダンと通話し、「開発室を出して」などと頼む。同じ成果物の画面が開く。

## 道具で動かす

- 送信案の確認: `python scripts/check_voice_draft_editor.py`。確認用アカウントの専用部屋・送信案を使い、スマホ幅の長文LINEとPC幅のメールで編集・保存・再読み込み・保存失敗後の再試行を確認する。電話は発信しない。`place_shot.py voice-stage --path "/voice-stage?room=<確認用部屋ID>" --phone --expect-visible 'textarea[aria-label="送信案の本文"]'` で画面を撮る。本人の送信案を書き換えない。

- `show_page_on_stage` → 本物の成果物。`read_screen` で今の画面の `page_id` と各操作先の `id`・`fingerprint` を読む。`operate_screen` でその3つをそのまま渡す。結果の画面を読み、保存・送信はその表示で確認する。
- `read_screen(query)` は現在描画された操作先を名前で絞る。仮想リストや別ページのデータは、そのサイトの検索欄で検索する。全体の台帳はない。
- `show_fact_on_stage` → 分かっている数字・短い選択肢の札。確認番号の発話は、漢数字を表示用の数字へ直す。
- `show_external_screen(source=browser|phone)` → 同じ操作セッションの写真。その後の browser/phone 操作でも更新する。
- 試験: `python scripts/check_voice_common_controls.py` は実際の3サイトの画面を、試験用の通話状態と結び付けて5操作ずつ行い、`.data/voice-proof/operations.json`、動画、写真へ残す。外部送信・実データ書込・電話発信は禁止した試験。数値は操作命令から結果までで、音声認識とモデル判断時間を含まない。

## 落とし穴

- 共通の操作はDOMの名前を使う。ラベルのない部品、canvasだけの操作、未描画のリスト項目、複雑なcontenteditableの編集にはそのまま使えない。新しい成果物はbuildスキルの声の操作条件に従う。
- 未分類のボタンは承認が必要。重要な操作の名前と危険度を付けると、通常の移動と確認が要る操作を区別できる。
- 別の画面・別の通話の操作先、更新されたボタン、無効な欄、上を覆われたボタンは押さない。結果が届かなければ再送せずに画面を読む。
- 2端末で通話画面を開いても、短い貸出時間で選ばれた片方の画面だけを操作する。
- 表示済みの外の画面は連続配信。固定幅のサイトや画面の向きの変更直後は、次の読み取りまで表示調整が必要な場合がある。Googleの追加認証や端末未接続があれば、その先を操作できるとは言わない。
- 実通話の開始は本人の明示許可が必要。試験だけで「言い終わって1秒」を達成したと言わない。

<!-- place_map:auto:start -->
## コードから（自動）

`python scripts/place_map.py stamp voice-stage` が書き直す。手で直さない。

- 見張るファイル: `frontend/src/app/artifacts/layout.tsx`, `frontend/src/app/voice-stage/page.tsx`, `frontend/src/components/artifacts/voice-controls-runtime.tsx`, `frontend/src/components/artifacts/voice-controls.ts`, `frontend/src/components/voice/stage-message-editor.tsx`, `frontend/src/components/voice/voice-stage.tsx`
- ラベル: 「送信案の本文」、「通話で届いた資料」
- 試験の印: 「script-editor」

<!-- place_map:files {"frontend/src/app/artifacts/layout.tsx": "9f39e3c770", "frontend/src/app/voice-stage/page.tsx": "e81e785639", "frontend/src/components/artifacts/voice-controls-runtime.tsx": "9d91ec619c", "frontend/src/components/artifacts/voice-controls.ts": "7441aa719a", "frontend/src/components/voice/stage-message-editor.tsx": "de8f01741f", "frontend/src/components/voice/voice-stage.tsx": "05da38478b"} -->
<!-- place_map:auto:end -->
