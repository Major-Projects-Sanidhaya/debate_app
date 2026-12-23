import { useDataChannel, useRoomContext } from '@livekit/components-react';
import { ConnectionState, RoomEvent } from 'livekit-client';
import { useCallback, useEffect, useRef, useState } from 'react';

import { encodeUtf8 } from '@/api/fact-check';
import {
  mergeLines,
  parseTranscriptMessage,
  syncCursor,
  TRANSCRIPT_TOPIC,
  type TranscriptLine,
  type TranscriptSyncMessage,
} from '@/api/transcript';

// A sync sent the moment we connect can be lost before the data channel is up.
// The agent answers every sync it gets, so ask again until it does.
const SYNC_RETRY_MS = 2_000;
const SYNC_ATTEMPTS = 5;

/** Live transcript lines, caught up with transcript_sync on every (re)connect. */
export function useTranscript(): TranscriptLine[] {
  const room = useRoomContext();
  const [lines, setLines] = useState<TranscriptLine[]>([]);
  const linesRef = useRef(lines);
  const retryTimer = useRef<ReturnType<typeof setTimeout> | null>(null);

  const onMessage = useCallback((message: { payload: Uint8Array }) => {
    const parsed = parseTranscriptMessage(message.payload);
    if (parsed === null) return; // off-contract payloads are ignored
    if (parsed.type === 'segment_batch' && retryTimer.current) {
      clearTimeout(retryTimer.current);
      retryTimer.current = null;
    }
    linesRef.current = mergeLines(linesRef.current, parsed.lines);
    setLines(linesRef.current);
  }, []);
  const { send } = useDataChannel(TRANSCRIPT_TOPIC, onMessage);

  useEffect(() => {
    const request = (attemptsLeft: number) => {
      if (retryTimer.current) clearTimeout(retryTimer.current);
      retryTimer.current =
        attemptsLeft > 1 ? setTimeout(() => request(attemptsLeft - 1), SYNC_RETRY_MS) : null;
      const message: TranscriptSyncMessage = {
        type: 'transcript_sync',
        after_seq: syncCursor(linesRef.current),
      };
      send(encodeUtf8(JSON.stringify(message)), { reliable: true }).catch(() => {});
    };
    const sync = () => request(SYNC_ATTEMPTS);
    if (room.state === ConnectionState.Connected) sync();
    room.on(RoomEvent.Connected, sync);
    room.on(RoomEvent.Reconnected, sync);
    return () => {
      if (retryTimer.current) clearTimeout(retryTimer.current);
      room.off(RoomEvent.Connected, sync);
      room.off(RoomEvent.Reconnected, sync);
    };
  }, [room, send]);

  return lines;
}
