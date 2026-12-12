'use client';

import { useEffect, useLayoutEffect, useMemo, useRef, useState } from 'react';

export type CallEditorCommand = {
  type: 'call-editor-command';
  room: string;
  content: string;
  rev: string;
  editorRev?: string;
  at: number;
  playing: boolean;
  selected: string;
  ids: string[];
};

type Editor = {
  room?: string;
  content?: string;
  editorRev?: string;
  ready: boolean;
  playing: boolean;
  selected: string | null;
  seekRev: number;
  position: () => number;
  seek: (seconds: number) => void;
  play: (playing: boolean) => void;
  select: (id: string) => void;
  refresh: () => void;
};

// Only this particular /call frame can drive the playhead. Changes to the
// project itself go through the normal editor save and revision checks.
export function useCallEditor(editor: Editor) {
  const { room, content, editorRev, ready, selected, playing } = editor;
  const live = useRef(editor);
  useLayoutEffect(() => {
    live.current = editor;
  });
  const [command, setCommand] = useState<CallEditorCommand>();
  const [applied, setApplied] = useState('');
  const seen = useRef('');
  useEffect(() => {
    if (
      !room ||
      !content ||
      window.parent === window ||
      new URLSearchParams(location.search).get('call') !== '1'
    )
      return;
    function receive(event: MessageEvent<CallEditorCommand>) {
      const cmd = event.data;
      if (
        event.origin !== location.origin ||
        event.source !== window.parent ||
        cmd?.type !== 'call-editor-command' ||
        cmd.room !== room ||
        cmd.content !== content ||
        !cmd.rev ||
        cmd.rev === seen.current
      )
        return;
      seen.current = cmd.rev;
      setCommand(cmd);
      if (cmd.editorRev && live.current.editorRev !== cmd.editorRev) live.current.refresh();
    }
    window.addEventListener('message', receive);
    window.parent.postMessage({ type: 'call-editor-ready', room, content }, location.origin);
    return () => {
      window.removeEventListener('message', receive);
      window.parent.postMessage(
        { type: 'call-editor-closed', room, content, rev: seen.current },
        location.origin,
      );
    };
  }, [room, content]);

  useLayoutEffect(() => {
    if (!command || applied === command.rev || !ready || content !== command.content) return;
    if (command.editorRev && command.editorRev !== editorRev) return;
    const e = live.current;
    e.seek(command.at);
    e.select(command.selected);
    e.play(command.playing);
    setApplied(command.rev);
  }, [command, applied, ready, editorRev, content]);

  useEffect(() => {
    if (!command || command.rev !== applied || command.content !== content) return;
    const send = () =>
      window.parent.postMessage(
        {
          type: 'call-editor-focus',
          room,
          content,
          rev: applied,
          editorRev,
          at: live.current.position(),
          playing,
          selected: selected || '',
          ready,
        },
        location.origin,
      );
    send();
    const timer = window.setInterval(send, playing ? 300 : 1500);
    return () => clearInterval(timer);
  }, [command, applied, room, content, editorRev, playing, selected, ready, editor.seekRev]);

  return useMemo(() => new Map(command?.ids.map((id, i) => [id, i + 1])), [command]);
}
