---
place: call
name: 部屋を選ばない通話
open: /call
ready: 'main[aria-label="ダンとの通話"] button'
reach: ダンに電話する
watches:
  - frontend/src/app/call/page.tsx
speak: |
  - やることの一覧で通話中と通話後に案件ごとの状態、確認待ち、成果を見られる。
---
# 通話画面
発信しない確認は scripts/check_call_plain.py の模擬接続を使う。通話中の表示領域は 687×492 でも操作できること。
