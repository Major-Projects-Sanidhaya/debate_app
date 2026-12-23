// Live transcript on the LiveKit data channel (topic "transcript").
// Field names mirror contracts/data-channel.md exactly — do not rename.

import { decodeUtf8 } from '@/api/fact-check';
import type { Stance } from '@/api/types';

export const TRANSCRIPT_TOPIC = 'transcript';

export interface TranscriptLine {
  seq: number;
  stance: Stance;
  text: string;
  final: boolean;
  start_ms: number;
  end_ms: number;
}

export type TranscriptMessage =
  | { type: 'segment'; lines: TranscriptLine[] }
  // The answer to a transcript_sync; empty when nothing was missed.
  | { type: 'segment_batch'; lines: TranscriptLine[] };

export type TranscriptSyncMessage = { type: 'transcript_sync'; after_seq: number };

const isCount = (v: unknown): v is number => Number.isInteger(v) && (v as number) >= 0;

function parseLine(raw: unknown): TranscriptLine | null {
  if (!raw || typeof raw !== 'object') return null;
  const { seq, stance, text, final, start_ms, end_ms } = raw as Record<string, unknown>;
  if (
    isCount(seq) &&
    (stance === 'pro' || stance === 'con') &&
    typeof text === 'string' &&
    typeof final === 'boolean' &&
    isCount(start_ms) &&
    isCount(end_ms)
  ) {
    return { seq, stance, text, final, start_ms, end_ms };
  }
  return null;
}

/** Defensive parse of agent messages; returns null for anything off-contract. */
export function parseTranscriptMessage(payload: Uint8Array): TranscriptMessage | null {
  let msg: unknown;
  try {
    msg = JSON.parse(decodeUtf8(payload));
  } catch {
    return null;
  }
  if (!msg || typeof msg !== 'object') return null;
  const m = msg as Record<string, unknown>;

  if (m.type === 'segment') {
    const line = parseLine(m);
    return line ? { type: 'segment', lines: [line] } : null;
  }
  if (m.type === 'segment_batch' && Array.isArray(m.segments)) {
    const lines = m.segments
      .map(parseLine)
      .filter((l): l is TranscriptLine => l !== null && l.final);
    return { type: 'segment_batch', lines };
  }
  return null; // unknown types are ignored by design
}

/**
 * Merges lines into a seq-ordered list. Finals win over interims, and interims
 * travel on an unordered lossy channel, so stale ones are dropped. Returns the
 * same array when nothing changed.
 */
export function mergeLines(
  lines: TranscriptLine[],
  incoming: TranscriptLine[],
): TranscriptLine[] {
  let next = lines;
  for (const line of incoming) {
    const existing = next.find((l) => l.seq === line.seq);
    if (existing?.final) continue;
    if (!line.final) {
      if (existing && existing.end_ms > line.end_ms) continue;
      if (next.some((l) => l.stance === line.stance && l.seq > line.seq)) continue;
    }
    next = next.filter(
      // A speaker's older interim that never got a final was abandoned.
      (l) =>
        l.seq !== line.seq && (l.final || l.stance !== line.stance || l.seq > line.seq),
    );
    const at = next.findIndex((l) => l.seq > line.seq);
    next.splice(at === -1 ? next.length : at, 0, line);
  }
  return next;
}

/**
 * after_seq for transcript_sync: the last seq before the first gap in our
 * finals. Finals can arrive out of order, so the highest seq could skip one.
 */
export function syncCursor(lines: TranscriptLine[]): number {
  let cursor = 0;
  for (const line of lines) {
    if (!line.final || line.seq !== cursor + 1) break;
    cursor = line.seq;
  }
  return cursor;
}
