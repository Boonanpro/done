"""Collect/read owner evidence for the current work or a previous work of the same client."""
import argparse
import json
import sys
from pathlib import Path

from dotenv import load_dotenv

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
if __name__ == '__main__':
    load_dotenv(ROOT / '.env')
from app.services import edit_feedback_sources as S


def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument('--room', required=True, help='asset room')
    p.add_argument('--work', required=True, help='content id')
    verbs = p.add_subparsers(dest='action', required=True)
    verbs.add_parser('collect')
    verbs.add_parser('decisions')
    read = verbs.add_parser('read')
    read.add_argument('--source', choices=['chat', 'clip', 'manual', 'loom', 'voice'])
    msg = verbs.add_parser('message')
    msg.add_argument('origin')
    msg.add_argument('id')
    loom = verbs.add_parser('loom')
    for arg in ('recording', 'transcript', 'clock', 'quote'):
        loom.add_argument(arg)
    full = verbs.add_parser('loom-transcript')
    full.add_argument('recording')
    full.add_argument('transcript')
    decision = verbs.add_parser('learn')
    for arg in ('scene', 'version', 'basis', 'words', 'applied'):
        decision.add_argument('--' + arg, required=True)
    decision.add_argument('--ref', action='append', default=[])
    args = p.parse_args()
    scope = (args.room, args.work)
    if args.action == 'read':
        for row in S.read(*scope, args.source):
            print(json.dumps(row, ensure_ascii=False))
    elif args.action == 'decisions':
        print(json.dumps(S.decisions(*scope), ensure_ascii=False))
    elif args.action == 'learn':
        print(S.learn(*scope, args.scene, args.version, args.ref, args.basis, args.words, args.applied))
    elif args.action == 'collect':
        S.collect(*scope)
    elif args.action == 'message':
        S.from_other_room(*scope, args.origin, args.id)
    elif args.action == 'loom-transcript':
        from app.services.owner_recordings import LOOM_RE
        match = LOOM_RE.match(args.recording)
        if not match:
            p.error('Loomの録画URLが必要です')
        S.loom_transcript(*scope, match[1].lower(), Path(args.transcript).read_text(encoding='utf-8').splitlines())
    else:
        S.loom(*scope, args.recording, args.transcript, args.clock, args.quote)


if __name__ == '__main__':
    main()
