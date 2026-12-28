---
place: script-listen
name: 台本室（台本を聞いて直す画面）
open: /script-listen?doc=1YrEXisxuge_SOmcFNJ_7ecPjTxGQSVwOice25RYBfbA
ready: '[data-testid="script-editor"] [data-para], [data-testid="script-reader"] [data-para]'
watches: [frontend/src/components/script-listen/reader.tsx, frontend/src/components/script-listen/listen-share.tsx, frontend/src/app/script-listen/layout.tsx, app/services/script_reader.py, frontend/src/app/script-listen/page.tsx, frontend/src/components/script-listen/listen-screen.tsx, frontend/src/components/script-listen/editor-dom.ts, frontend/src/components/script-listen/listen-cards.tsx, frontend/src/lib/script-listen-api.ts, app/api/script_listen_screen.py, app/services/script_listen.py]
errors: [このドキュメントを開けませんでした, 読む文がありません]
speak: |
  - 台本室。台本の Google ドキュメントを読み上げで聞き、その場で直し、コメントでダンとやり取りする画面です。
  - 「閲覧リンク」で許可した台本は、その台本室のURLを渡せば誰でもログインせずに本文を読めます。「閲覧の共有を停止」で止められます。開いたままでも直しは数秒以内に出て、話し手は色分けされます。提案は承認するまで出ません。「編集用の共有」は相手が直せるGoogleドキュメントの写しです。
  - 撮る時に開くのは中村さんの台本（④2本目）。開くだけでは台本は変わらない。直す確かめは消してよい写しで scripts/check_script_listen.py を使う。
shows: []
fingerprint: 7779c051c41119c1
described: 220f1ee011d32f2d
last_review: "2026-12-27 説明は変えない: 古いスマホでも台本が開くように通信の待ち時間を調整"
---
# 台本室（台本を聞いて直す画面）

/script-listen?doc=<Google ドキュメントの ID か URL>。PC とスマホ。台本の正本は Google ドキュメントで、この画面はその中身をそのまま出す。

## 中にある物

- 上の帯: 台本の題、「コメント N」（PC は解決済みの出し入れ、スマホは全部のコメントと提案の欄）、声の選び、「閲覧リンク」（許可すると同じURLでログインなしで確定した台本の本文を読める。開いたまま、台本室で直すと保存から約1秒、Google ドキュメントで直すと3〜4秒で変わる。話し手は「＃名前」の札と横の線と字が人物の色。色は名前の順で決まり、台本室と同じ。編集、コメント、提案、画像やチャットは出さない）、「編集用の共有」（`[data-testid="share-copy"]`。相手に送るリンクをコピーする。リンク先は作業用ではなくお客さん用の写しで、リンクを知る人は誰でも編集・コメントできる。初めて押した時に写しができ、台本が写しより進んでいれば欄に「今の台本に更新する」が出る。app/services/script_share.py、2026-11-20 本人）、「ドキュメント」（元の Google ドキュメントを開く）。右の「ダンと台本」の会話の欄は白い地（`.theme-light`、11/20 本人「黒じゃなくて白に」）。
- 本文（`[data-testid="script-editor"]`）: タイトル、白い枠の中のサムネ・タイトル・前提と狙い（読まない）、「◎台本」から下の本文。全体が1枚の編集面で、文や段落ごとの枠は無い（2026-11-19 本人「黄色い枠…余計なものを付けるな。Googleドキュメントと同じくらいの使い勝手にしろ」）。
  - 本文の動画は再生前から映像の一場面が大きく見える。再生しても同じ大きさで、読み上げは止まる。
  - PCでは本文の右端のスクロールバーを上下にドラッグして読む。チャットの幅を変える時は、境目のチャット側を左右にドラッグする。
  - 鳴っている文に薄い橙の帯（打っている間は消える）。コメントの付いた文は薄い黄色。提案は緑の下線（足す）・赤の線（消す）。みきさんの提案は紫。ダンの提案をみきさんが書き換えた所は、ダンの字が緑・赤のまま、打った字だけ紫（`[data-who="dan"]`、11/21）。
  - 押し方（11/21 本人「1回は何もせず、2回で紐づいてるコメントやカードに遷移」）: PC は1回押すとカーソルだけ、提案・コメントのある所をダブルクリックでその札へ。段落にマウスを乗せると左に ▶（`[data-testid="play-para"]`、鳴っていれば ‖）が出て、そこから聞く。文字から ▶ へ左に動かしても消えない（本文の左に見えない帯 `[data-play-gutter]`、11/21 本人「押そうとすると消える」）。スマホは1回でそこで直せ、2回続けて押すと札（札の無い所は再生・停止）。
  - 段落をまたいで選べる。選ぶと、PC は本文と右の札の間、スマホは選んだ所の下に丸いコメントの印（「コメントを追加」）。
  - Enter で改行、Ctrl+Z で戻す、Ctrl+Shift+Z / Ctrl+Y でやり直し、Ctrl+B で太字。打つのを止めると、変わった段落が自動でドキュメントに入る。
- 右の余白（PC）: コメントの札（返事・解決）と提案の札（承認・却下）が、その文の横に並ぶ。札の中の発言は、書き手ごとに丸い頭文字と色の吹き出し（みきさん＝紫の「み」、ダン＝水色の「ダ」、ほかの人＝灰色。`[data-msg-who]`、11/21 本人「誰のメッセージか分かりやすく」）。スマホは下から出る欄。
- サムネ: 白い枠の中のサムネの「✎ サムネを直す」（またはサムネの絵）を押すと、本文の所にサムネの編集が開く（部品を選ぶ・書き込む・文字・仕上げ・一覧で見る）。PC は右の「ダンと台本」の会話がそのまま横に残り、スマホは右下の丸いボタンで会話が下に出る。部品を押すと会話の入力欄の上に「選んだ部品：…」、ペンで描くと「ペンの書き込み N本」の札が付き、送ると赤い枠・線を重ねたサムネの絵と一緒にダンへ届く（2026-11-21 本人「要素クリックしてもそれがチャットに添付されない」）。「台本に戻る」で閉じると、直した形がドキュメントの絵に入る。
- 下の帯（1段だけ）: 何文目か・残りの時間、前の文・聞く/止める・次の文、今の速さのボタン（`[data-testid="speed-toggle"]`）。押すと上に速さの欄（`[data-testid="speed-panel"]`）が開き、スライダー（1〜4倍）とよく使う速さ（1・1.25・1.5・2・2.5・3・4倍）で選ぶ。欄の外を押すと閉じる（2026-12-08 本人「選択肢を全部ページに書くんじゃなく、タップしたら開いてスライダーで」）。
- スマホでは、台本を下へ送ると上の帯（`[data-testid="listen-topbar"]`）が折りたたまれて隠れ、少し上へ戻すか一番上に来ると出てくる。PC は帯をいつも出す（12/8 本人「画面上部の帯も折りたたんで見えないように」）。

## 行き方（みきさんから見て）

台本を出した時にダンが貼る「聞いてチェック」のリンク。PC はブラウザ、スマホはアプリの中のページとして開く（1.0.113 から。左上の戻るでチャットに戻る。URL をそのまま書いても押せる）。

## 道具で動かす

- 読む・直す・コメントの裏側: app/services/script_listen.py（read・replace・decide・comments）。
- 通しの確かめ: `python scripts/check_script_listen.py --base https://dan.paina.info --doc <ID> --edit-doc <消してよい写し> [--phone] [--comment]`。写しの作り方と片付けは記憶 project-script-listen-screen-20261118。

## 落とし穴

- 撮る道具のテスト用アカウントは持ち主ではないので、編集画面は出ない（共有していない台本は「共有されていません」）。閲覧ページは閲覧を許可した台本を `--path` で開いて撮り、編集画面はダンのブラウザ（本人のログイン）で見る。

<!-- place_map:auto:start -->
## コードから（自動）

`python scripts/place_map.py stamp script-listen` が書き直す。手で直さない。

- 見張るファイル: `app/api/script_listen_screen.py`, `app/services/script_listen.py`, `app/services/script_reader.py`, `frontend/src/app/script-listen/layout.tsx`, `frontend/src/app/script-listen/page.tsx`, `frontend/src/components/script-listen/editor-dom.ts`, `frontend/src/components/script-listen/listen-cards.tsx`, `frontend/src/components/script-listen/listen-screen.tsx`, `frontend/src/components/script-listen/listen-share.tsx`, `frontend/src/components/script-listen/reader.tsx`, `frontend/src/lib/script-listen-api.ts`
- ラベル: 「書き方」、「ドキュメント」、「ダンの作業の様子を見る」、「前の文」、「次の文」、「ダンと台本」、「閉じる」、「ダンが直している所へ」、「コメントを追加」、「編集用の共有」、「台本室の閲覧リンク」、「閲覧用URL」
- 試験の印: 「thread-gone」、「card-dan-line」、「script-editor」、「listen-topbar」、「chat-toggle」、「compare-toggle」、「play-para」、「dan-bar」、「ref-panel」、「now-speaker」、「listen-thumb」、「dan-glow」、「share-copy」、「share-panel」、「share-follow」、「script-reader」、「reader-link」
- ボタンの字: 「開く」、「やめる」
- 見出し: 「台本室」、「台本室の閲覧リンク」

<!-- place_map:files {"app/api/script_listen_screen.py": "08fedf3c4c", "app/services/script_listen.py": "aded935320", "app/services/script_reader.py": "8c9eed2529", "frontend/src/app/script-listen/layout.tsx": "a7d090996c", "frontend/src/app/script-listen/page.tsx": "6fe389e2f9", "frontend/src/components/script-listen/editor-dom.ts": "401fb636f6", "frontend/src/components/script-listen/listen-cards.tsx": "0377607853", "frontend/src/components/script-listen/listen-screen.tsx": "6bb180326b", "frontend/src/components/script-listen/listen-share.tsx": "7f098b2e21", "frontend/src/components/script-listen/reader.tsx": "61bbdbae06", "frontend/src/lib/script-listen-api.ts": "897d5ca2cb"} -->
<!-- place_map:auto:end -->
