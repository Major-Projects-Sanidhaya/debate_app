// Debate history on debate-api. Field names mirror contracts/rest.md exactly —
// do not rename. The functions below are plain logic so they can be unit-tested.

import type {
  FactCheckDepth,
  VerdictConfidence,
  VerdictSource,
  VerdictValue,
} from '@/api/fact-check';
import type { FactCheckMode, Stance, Topic } from '@/api/types';

export type AnalysisStatus = 'none' | 'pending' | 'done' | 'failed';

export interface DebateSummary {
  match_id: string;
  topic: Topic;
  your_stance: Stance;
  started_at: string; // ISO 8601
  ended_at: string | null;
  segment_count: number;
  fact_check_count: number;
  analysis_status: AnalysisStatus;
}

export interface DebatePage {
  debates: DebateSummary[];
  next_before: string | null;
}

export interface HistorySegment {
  seq: number;
  stance: Stance;
  text: string;
  start_ms: number;
  end_ms: number;
}

export interface HistoryFactCheck {
  id: string;
  after_seq: number | null;
  speaker_stance: Stance;
  mode: FactCheckMode;
  depth: FactCheckDepth;
  claim: string;
  verdict: VerdictValue;
  confidence: VerdictConfidence;
  summary: string;
  sources: VerdictSource[];
  explanation: string | null;
  key_points: string[] | null;
}

export interface DebateDetail extends DebateSummary {
  segments: HistorySegment[];
  fact_checks: HistoryFactCheck[];
}

export interface Finding {
  speaker_stance: Stance;
  segment_seqs: number[];
  quote: string;
  fallacy: string;
  explanation: string;
  confidence: VerdictConfidence;
  charitable_reading: string;
}

export interface SpeakerSummary {
  summary: string;
  strongest_argument: string;
}

export interface AnalysisResult {
  findings: Finding[];
  summary: Record<Stance, SpeakerSummary>;
}

export interface Analysis {
  status: AnalysisStatus;
  result: AnalysisResult | null;
}

const FALLACY_LABELS: Record<string, string> = {
  ad_hominem: 'Ad hominem',
  anecdotal: 'Anecdotal evidence',
  post_hoc: 'Post hoc (after, so because of)',
};

/** "slippery_slope" -> "Slippery slope". */
export function fallacyLabel(fallacy: string): string {
  const words = fallacy.replace(/_/g, ' ');
  return FALLACY_LABELS[fallacy] ?? words.charAt(0).toUpperCase() + words.slice(1);
}

export type TimelineItem =
  | { kind: 'segment'; key: string; segment: HistorySegment }
  | { kind: 'verdict'; key: string; check: HistoryFactCheck };

/** Segments in order, each followed by the verdicts on it. */
export function buildTimeline(debate: DebateDetail): TimelineItem[] {
  const items: TimelineItem[] = [];
  const pending = [...debate.fact_checks];
  const take = (matches: (check: HistoryFactCheck) => boolean) => {
    for (const check of pending.filter(matches)) {
      pending.splice(pending.indexOf(check), 1);
      items.push({ kind: 'verdict', key: check.id, check });
    }
  };
  take((c) => c.after_seq === null);
  for (const segment of debate.segments) {
    items.push({ kind: 'segment', key: `s${segment.seq}`, segment });
    take((c) => c.after_seq === segment.seq);
  }
  take(() => true); // anything unplaced still has to be visible
  return items;
}

export interface TextPart {
  text: string;
  /** Index into the findings, or null for plain text. */
  finding: number | null;
}

/**
 * Splits each segment's text at the quotes of the findings. A quote can run over
 * several consecutive segments of its speaker, and is matched with whitespace
 * collapsed, like the server does. Where two overlap, the first one wins.
 */
export function highlightSegments(
  segments: HistorySegment[],
  findings: Finding[],
): Map<number, TextPart[]> {
  const owners = new Map<number, (number | null)[]>(
    segments.map((s) => [s.seq, Array<number | null>(s.text.length).fill(null)]),
  );

  findings.forEach((finding, index) => {
    const cited = new Set(finding.segment_seqs);
    // Collapsed text of the speaker's cited segments, and where each of its
    // characters came from. A segment that isn't cited breaks the run.
    let text = '';
    let origin: ({ seq: number; at: number } | null)[] = [];
    const quote = finding.quote.trim().replace(/\s+/g, ' ');
    const markRun = () => {
      const start = quote ? text.indexOf(quote) : -1;
      if (start !== -1) {
        for (const from of origin.slice(start, start + quote.length)) {
          const owner = from && owners.get(from.seq);
          if (from && owner && owner[from.at] === null) owner[from.at] = index;
        }
      }
      text = '';
      origin = [];
      return start !== -1;
    };
    for (const segment of segments) {
      if (segment.stance !== finding.speaker_stance) continue;
      if (!cited.has(segment.seq)) {
        if (markRun()) return;
        continue;
      }
      if (text && !text.endsWith(' ')) {
        text += ' ';
        origin.push(null);
      }
      for (let at = 0; at < segment.text.length; at++) {
        const space = /\s/.test(segment.text[at]);
        if (space && (text === '' || text.endsWith(' '))) continue;
        text += space ? ' ' : segment.text[at];
        origin.push({ seq: segment.seq, at });
      }
    }
    markRun();
  });

  return new Map(
    segments.map((segment) => {
      const parts: TextPart[] = [];
      owners.get(segment.seq)!.forEach((finding, at) => {
        const last = parts[parts.length - 1];
        if (last && last.finding === finding) last.text += segment.text[at];
        else parts.push({ text: segment.text[at], finding });
      });
      return [segment.seq, parts];
    }),
  );
}

/** The whole debate for the share sheet. Speakers are PRO and CON, not "you". */
export function toPlainText(debate: DebateDetail, analysis: AnalysisResult | null): string {
  const lines = [
    `Debate: ${debate.topic.title}`,
    new Date(debate.started_at).toLocaleString(),
    '',
    ...buildTimeline(debate).map((item) =>
      item.kind === 'segment'
        ? `${item.segment.stance.toUpperCase()}: ${item.segment.text}`
        : verdictText(item.check),
    ),
  ];
  if (analysis) {
    lines.push('', 'FALLACY CHECK (by AI, can be wrong)');
    if (analysis.findings.length === 0) lines.push('No fallacies found.');
    for (const f of analysis.findings) {
      lines.push(
        `- ${f.speaker_stance.toUpperCase()}, ${fallacyLabel(f.fallacy)} (${f.confidence} confidence): “${f.quote}”`,
        `  ${f.explanation}`,
        `  Charitable reading: ${f.charitable_reading}`,
      );
    }
    for (const stance of ['pro', 'con'] as const) {
      const { summary, strongest_argument } = analysis.summary[stance];
      lines.push('', `${stance.toUpperCase()}: ${summary}`, `Strongest argument: ${strongest_argument}`);
    }
  }
  return lines.join('\n');
}

function verdictText(check: HistoryFactCheck): string {
  const sources = check.sources.map((s) => `\n    ${s.title}: ${s.url}`).join('');
  return (
    `  [Fact check, ${check.speaker_stance.toUpperCase()}: “${check.claim}” ` +
    `${check.verdict.toUpperCase()} (${check.confidence} confidence). ` +
    `${check.explanation ?? check.summary}${sources}]`
  );
}
