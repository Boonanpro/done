---
place: mobile
name: スマホのダンのアプリ（Galaxy）
reach: Mac mini に USB でつないだ開発用の Galaxy S24 を phone の道具で開く（ブラウザでは開けない）
speak: |
  - スマホのアプリは PC と同じ部屋と会話を読むが、描き方が違う。表・見出し・コード・太字と ```openui-lang の部品は描くが、番号と点の並びは「1.」「-」の文字のまま出る。
  - 画像・動画は [添付画像: …] などの印から出る。PC の成果物タブは無く、成果物は押した時だけ公開版の写しをブラウザで開く。
watches:
  - mobile/App.tsx
  - mobile/done-dashboard.tsx
  - mobile/dashboard-state.ts
  - mobile/chat-markdown.tsx
  - mobile/markdown-blocks.ts
  - mobile/chat-shapes*.ts*
  - mobile/chatTimeline.ts
  - mobile/send-card.tsx
  - mobile/draft-body-editor.tsx
fingerprint: d2e8d2ead8b61779
described: d0f25bf37c958c40
last_review: "2026-12-17 説明は変えない: Doneの未読件数をほかの部屋にそろえた。表示と開き方は同じ。"
---
# スマホのダンのアプリ

みきさんが外でダンと話す画面。部屋の一覧、会話、通話、成果物を開くボタンがある。

## 中にある物

- `rooms` 部屋の一覧。Doneに未読があるとホームの吹き出しに件数が付き、プロジェクト一覧の先頭にもDoneが出る。別のタブでは下の「ホーム」に同じ件数が付く。Doneのチャットを開いて既読になると、件数と一覧のDoneの行が消える。
- `chat` 会話。本文は `mobile/chat-markdown.tsx` が段落・見出し・表・コードに分けて描き、文中の太字・コード・斜体は `renderInlineMarkdown`（mobile/App.tsx）が描く。部品は `mobile/chat-shapes.tsx`、描けない部品は読める文章にする。地図（タイルの計算は `mobile/chat-shapes-map-geometry.ts`）・写真の札・引用・出どころ・動画のコマ・前後の画像も描き、ピン・札・コマを押すと「<題> → <押した物>」が本人の発言として届く（1.0.90 から）。
- `voice-draft` 会話の「声で下書きを直す」リンクを押すと、アプリの中で練習用の文面が開く。画面を開くと常時録音がマイクを空ける。「マイクを確認」で音が届くか確かめ、「で話す」で声を使って本文を直せる。送信案では「声で直す」から開き、本文を「保存」する。閉じると常時録音が再開する。
- `live-rows` 作業中の数行（mobile/chatTimeline.ts）。
- `send-card` 送信案。本文は省略せず、会話をスクロールして最後まで読める。本文を押すと編集画面が開き、キーボードの上に収まる入力欄の中をスクロールして編集する。打った文は、手を止めるか「編集を終える」を押すとその場で保存され、カードの右上に「保存しました」と出る（送信はされない）。保存できない時は文を画面に残し、その旨をカードに出す。
- `voice` チャット入力欄の横の電話マークで通話を始める。長押しで音声機器を選べる。通話中の「手描きボード」を開いて指で描ける。閉じても通話は続き、もう一度開くと描き足せる。
- `summon` ダンが本人を今すぐ呼ぶ通知（1.0.82〜）。チャンネル「ダンからの呼び出し」で目覚ましのような音とバイブ。最初の1回の後、30〜60秒ごとに鳴らし直す。押すと止まり、鳴らし直しの方を押すとその部屋で通話が始まって、ダンが呼んだ理由を言う。
- `pinebuds-reading` 設定の「ヒソヒソ声の読み上げ」（S25 など対応する端末だけ。mobile/pinebuds-reading.tsx）。PineBuds を付けて、出てくる文を小声で読み上げると、本人の Mac に集まる（Whisper を本人の小声で鍛えるため、300文）。戻るで設定へ。
- `script-page` 会話の台本室のリンク（/script-listen）を押すと、ブラウザに移らずアプリの中のページで開く（1.0.113 から）。左上の戻るかスマホの戻る操作で会話に戻り、右上のボタンでブラウザに開く。文中にそのまま書いた URL も押せるリンクになる（`コード` の中は除く）。
- `open-artifact` 成果物を、使い捨ての入館証を付けて公開版の写しで開く（/enter）。

## 行き方（みきさんから見て）

- ホーム画面のダンのアプリを開く → 部屋を選ぶ。

## 道具で動かす

前提:

- 開発用の Galaxy S24 が Mac mini に USB でつながり、ロックが外れている（記憶の project-galaxy-s24-dev-phone-20261024）。本人のスマホは使わない。

- **会話の見え方。** `phone` の道具で `open`（アプリの package）→ 部屋を選ぶ → `read` で部品の一覧、見た目は `screenshot`。
- **ブラウザの道具では開けない。** `place_shot.py mobile` は UNREACHABLE を返す。

## 落とし穴

- アプリの画面を直したら、アプリを作り直して入れ直すまで変わらない（版が上がる。記憶の reference-mac-android-build）。
- PC で直した描き方（chat-shapes）は、アプリの写し（mobile/chat-shapes*）にも写す。

<!-- place_map:auto:start -->
## コードから（自動）

`python scripts/place_map.py stamp mobile` が書き直す。手で直さない。

- 見張るファイル: `mobile/App.tsx`, `mobile/chat-markdown.tsx`, `mobile/chat-shapes-answer-sends.ts`, `mobile/chat-shapes-answers.ts`, `mobile/chat-shapes-chart-geometry.ts`, `mobile/chat-shapes-job-report.ts`, `mobile/chat-shapes-live-line.ts`, `mobile/chat-shapes-map-geometry.ts`, `mobile/chat-shapes-plain.ts`, `mobile/chat-shapes-schema.ts`, `mobile/chat-shapes-use-answer-send.ts`, `mobile/chat-shapes.tsx`, `mobile/chatTimeline.ts`, `mobile/dashboard-state.ts`, `mobile/done-dashboard.tsx`, `mobile/draft-body-editor.tsx`, `mobile/markdown-blocks.ts`, `mobile/send-card.tsx`

<!-- place_map:files {"mobile/App.tsx": "ed09502189", "mobile/chat-markdown.tsx": "6138f892a5", "mobile/chat-shapes-answer-sends.ts": "cfb8091ea4", "mobile/chat-shapes-answers.ts": "627b924799", "mobile/chat-shapes-chart-geometry.ts": "bc8c8b4951", "mobile/chat-shapes-job-report.ts": "ec51b5dac3", "mobile/chat-shapes-live-line.ts": "1c45000b28", "mobile/chat-shapes-map-geometry.ts": "126abfee3c", "mobile/chat-shapes-plain.ts": "bb6a532c75", "mobile/chat-shapes-schema.ts": "911f203bc6", "mobile/chat-shapes-use-answer-send.ts": "fee1a83345", "mobile/chat-shapes.tsx": "601612ec56", "mobile/chatTimeline.ts": "9d2003da77", "mobile/dashboard-state.ts": "30995a6b8e", "mobile/done-dashboard.tsx": "47bc388288", "mobile/draft-body-editor.tsx": "38639d86f5", "mobile/markdown-blocks.ts": "82902f1033", "mobile/send-card.tsx": "d8cc9aa4c7"} -->
<!-- place_map:auto:end -->
