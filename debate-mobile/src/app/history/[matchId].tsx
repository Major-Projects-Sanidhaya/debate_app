import { router, useLocalSearchParams } from 'expo-router';
import { useCallback, useEffect, useMemo, useState } from 'react';
import {
  Alert,
  FlatList,
  Modal,
  Pressable,
  ScrollView,
  Share,
  StyleSheet,
  Text,
  View,
} from 'react-native';

import { authed } from '@/api/authed';
import { api, ApiError } from '@/api/client';
import {
  buildTimeline,
  fallacyLabel,
  highlightSegments,
  toPlainText,
  type Analysis,
  type DebateDetail,
  type Finding,
  type HistorySegment,
  type TextPart,
} from '@/api/history';
import type { Stance } from '@/api/types';
import { VerdictCard } from '@/components/fact-check';
import { Button, colors, Screen } from '@/components/ui';

const POLL_MS = 3_000;
const FALLACY_COLOR = '#D29922';

export default function DebateScreen() {
  const { matchId } = useLocalSearchParams<{ matchId: string }>();
  const [debate, setDebate] = useState<DebateDetail | null>(null);
  const [analysis, setAnalysis] = useState<Analysis | null>(null);
  const [loadError, setLoadError] = useState<string | null>(null);
  const [notice, setNotice] = useState<string | null>(null);
  const [starting, setStarting] = useState(false);
  const [removing, setRemoving] = useState(false);
  const [opened, setOpened] = useState<Finding | null>(null);

  const load = useCallback(async () => {
    setLoadError(null);
    try {
      const [detail, current] = await Promise.all([
        authed((token) => api.getDebate(token, matchId)),
        authed((token) => api.getAnalysis(token, matchId)),
      ]);
      setDebate(detail);
      setAnalysis(current);
    } catch (err) {
      setLoadError(
        err instanceof ApiError && err.status === 404
          ? 'This debate is no longer available.'
          : 'Could not load this debate.',
      );
    }
  }, [matchId]);

  useEffect(() => {
    void load();
  }, [load]);

  // Poll while it runs, whoever started it. A failed poll is simply retried.
  const pending = analysis?.status === 'pending';
  useEffect(() => {
    if (!pending) return;
    let stopped = false;
    let timer: ReturnType<typeof setTimeout>;
    const poll = async () => {
      try {
        const current = await authed((token) => api.getAnalysis(token, matchId));
        if (!stopped) setAnalysis(current);
        if (current.status !== 'pending') return;
      } catch {
        // retried below
      }
      if (!stopped) timer = setTimeout(poll, POLL_MS);
    };
    timer = setTimeout(poll, POLL_MS);
    return () => {
      stopped = true;
      clearTimeout(timer);
    };
  }, [matchId, pending]);

  const result = analysis?.status === 'done' ? analysis.result : null;
  const timeline = useMemo(() => (debate ? buildTimeline(debate) : []), [debate]);
  const parts = useMemo(
    () => highlightSegments(debate?.segments ?? [], result?.findings ?? []),
    [debate, result],
  );

  const startAnalysis = async () => {
    setStarting(true);
    setNotice(null);
    try {
      setAnalysis(await authed((token) => api.startAnalysis(token, matchId)));
    } catch (err) {
      // 409 and 429 explain themselves; the rest is not worth showing raw.
      const explained = err instanceof ApiError && [409, 429].includes(err.status);
      setNotice(explained ? err.message : 'Could not start the fallacy check. Try again later.');
    } finally {
      setStarting(false);
    }
  };

  const remove = async () => {
    setRemoving(true);
    try {
      await authed((token) => api.removeDebate(token, matchId));
      router.back();
    } catch {
      setNotice('Could not delete this debate. Try again.');
      setRemoving(false);
    }
  };

  const confirmRemove = () =>
    Alert.alert(
      'Delete from your history?',
      'It disappears for you now and cannot be brought back. Your opponent keeps their copy ' +
        'until they delete it too or either of you deletes your account, or for 90 days.',
      [
        { text: 'Cancel', style: 'cancel' },
        { text: 'Delete', style: 'destructive', onPress: () => void remove() },
      ],
    );

  if (!debate) {
    return (
      <Screen style={styles.container}>
        <View style={styles.center}>
          <Text style={styles.dim}>{loadError ?? 'Loading…'}</Text>
          {loadError ? (
            <Button label="Retry" variant="secondary" onPress={() => void load()} />
          ) : null}
        </View>
        <Button label="Back" variant="secondary" onPress={() => router.back()} />
      </Screen>
    );
  }

  return (
    <Screen style={styles.container}>
      <Text style={styles.heading}>{debate.topic.title}</Text>
      <Text style={styles.dim}>
        {new Date(debate.started_at).toLocaleString()} · You argued{' '}
        {debate.your_stance.toUpperCase()}
      </Text>

      <FlatList
        style={styles.list}
        data={timeline}
        keyExtractor={(item) => item.key}
        renderItem={({ item }) =>
          item.kind === 'segment' ? (
            <SegmentLine
              segment={item.segment}
              parts={parts.get(item.segment.seq) ?? []}
              mine={item.segment.stance === debate.your_stance}
              onOpen={(index) => setOpened(result?.findings[index] ?? null)}
            />
          ) : (
            <VerdictCard
              verdict={{ ...item.check, key_points: item.check.key_points ?? [] }}
              yourStance={debate.your_stance}
            />
          )
        }
        ListEmptyComponent={<Text style={styles.empty}>Nothing was transcribed.</Text>}
        ListFooterComponent={
          result ? (
            <AnalysisSummary
              findings={result.findings}
              summary={result.summary}
              yourStance={debate.your_stance}
              onOpen={setOpened}
            />
          ) : null
        }
      />

      {notice ? <Text style={styles.notice}>{notice}</Text> : null}
      {analysis?.status === 'failed' && !notice ? (
        <Text style={styles.notice}>The fallacy check did not finish. You can start it again.</Text>
      ) : null}
      {debate.segments.length > 0 && !result ? (
        <Button
          label={pending ? 'Checking for fallacies…' : 'Check for fallacies'}
          disabled={pending}
          loading={starting}
          onPress={() => void startAnalysis()}
        />
      ) : null}
      <View style={styles.actions}>
        <Button label="Back" variant="secondary" onPress={() => router.back()} />
        <Button
          label="Share"
          variant="secondary"
          onPress={() => void Share.share({ message: toPlainText(debate, result) }).catch(() => {})}
        />
        <Button label="Delete" variant="danger" loading={removing} onPress={confirmRemove} />
      </View>

      <FindingModal
        finding={opened}
        debate={debate}
        onClose={() => setOpened(null)}
      />
    </Screen>
  );
}

const who = (stance: Stance, yourStance: Stance) => (stance === yourStance ? 'You' : 'Opponent');

function SegmentLine({
  segment,
  parts,
  mine,
  onOpen,
}: {
  segment: HistorySegment;
  parts: TextPart[];
  mine: boolean;
  onOpen: (finding: number) => void;
}) {
  return (
    <Text style={styles.line}>
      <Text style={{ color: segment.stance === 'pro' ? colors.pro : colors.con, fontWeight: '700' }}>
        {mine ? 'You' : 'Opponent'}
      </Text>
      {'  '}
      {parts.map(({ text, finding }, index) =>
        finding === null ? (
          text
        ) : (
          <Text
            key={index}
            style={styles.highlight}
            accessibilityRole="button"
            onPress={() => onOpen(finding)}
          >
            {text}
          </Text>
        ),
      )}
    </Text>
  );
}

function AnalysisSummary({
  findings,
  summary,
  yourStance,
  onOpen,
}: {
  findings: Finding[];
  summary: Record<Stance, { summary: string; strongest_argument: string }>;
  yourStance: Stance;
  onOpen: (finding: Finding) => void;
}) {
  return (
    <View style={styles.summary}>
      <Text style={styles.summaryTitle}>Fallacy check</Text>
      <Text style={styles.dim}>
        {findings.length === 0
          ? 'No fallacies found.'
          : 'Tap one for the explanation. Highlighted in the transcript above.'}{' '}
        Made by AI from an automatic transcript, so it can be wrong. You both see the same result.
      </Text>
      {findings.map((finding, index) => (
        <Pressable key={index} onPress={() => onOpen(finding)} style={styles.findingRow}>
          <Text style={styles.findingTitle}>
            {fallacyLabel(finding.fallacy)} · {who(finding.speaker_stance, yourStance)}
          </Text>
          <Text style={styles.body}>“{finding.quote}”</Text>
        </Pressable>
      ))}
      {(['pro', 'con'] as const).map((stance) => (
        <View key={stance} style={styles.speaker}>
          <Text style={{ color: colors[stance], fontWeight: '700' }}>
            {who(stance, yourStance)} ({stance.toUpperCase()})
          </Text>
          <Text style={styles.body}>{summary[stance].summary}</Text>
          <Text style={styles.body}>
            <Text style={styles.strong}>Strongest argument: </Text>
            {summary[stance].strongest_argument}
          </Text>
        </View>
      ))}
    </View>
  );
}

function FindingModal({
  finding,
  debate,
  onClose,
}: {
  finding: Finding | null;
  debate: DebateDetail;
  onClose: () => void;
}) {
  // What the opponent said first, for a strawman.
  const original = finding
    ? debate.segments.filter(
        (s) => finding.segment_seqs.includes(s.seq) && s.stance !== finding.speaker_stance,
      )
    : [];
  return (
    <Modal visible={finding !== null} transparent animationType="slide" onRequestClose={onClose}>
      <View style={styles.backdrop}>
        <View style={styles.modal}>
          {finding ? (
            <ScrollView contentContainerStyle={styles.modalContent}>
              <Text style={styles.summaryTitle}>{fallacyLabel(finding.fallacy)}</Text>
              <Text style={styles.dim}>
                {who(finding.speaker_stance, debate.your_stance)} · {finding.confidence} confidence
              </Text>
              {original.length > 0 ? (
                <Text style={styles.body}>
                  <Text style={styles.strong}>In reply to: </Text>“
                  {original.map((s) => s.text).join(' ')}”
                </Text>
              ) : null}
              <Text style={[styles.body, styles.quote]}>“{finding.quote}”</Text>
              <Text style={styles.body}>{finding.explanation}</Text>
              <Text style={styles.body}>
                <Text style={styles.strong}>Charitable reading: </Text>
                {finding.charitable_reading}
              </Text>
            </ScrollView>
          ) : null}
          <Button label="Close" variant="secondary" onPress={onClose} />
        </View>
      </View>
    </Modal>
  );
}

const styles = StyleSheet.create({
  container: { padding: 20, gap: 10 },
  center: { flex: 1, justifyContent: 'center', alignItems: 'center', gap: 14 },
  heading: { color: colors.text, fontSize: 24, fontWeight: '800' },
  dim: { color: colors.textDim, fontSize: 13, lineHeight: 19 },
  empty: { color: colors.textDim, textAlign: 'center', padding: 24 },
  list: { flex: 1 },
  line: { color: colors.text, fontSize: 15, lineHeight: 22, marginBottom: 8 },
  highlight: {
    backgroundColor: 'rgba(210, 153, 34, 0.25)',
    textDecorationLine: 'underline',
    textDecorationColor: FALLACY_COLOR,
  },
  notice: { color: FALLACY_COLOR, fontSize: 13, textAlign: 'center' },
  actions: { flexDirection: 'row', justifyContent: 'space-between', gap: 8 },
  summary: {
    backgroundColor: colors.surface,
    borderRadius: 12,
    borderWidth: 1,
    borderColor: colors.border,
    padding: 14,
    marginTop: 8,
    gap: 10,
  },
  summaryTitle: { color: colors.text, fontSize: 18, fontWeight: '700' },
  findingRow: { borderLeftWidth: 3, borderLeftColor: FALLACY_COLOR, paddingLeft: 10, gap: 2 },
  findingTitle: { color: FALLACY_COLOR, fontSize: 13, fontWeight: '700' },
  speaker: { gap: 4 },
  body: { color: colors.text, fontSize: 14, lineHeight: 21 },
  strong: { fontWeight: '700' },
  quote: { fontWeight: '600', borderLeftWidth: 3, borderLeftColor: FALLACY_COLOR, paddingLeft: 10 },
  backdrop: { flex: 1, justifyContent: 'flex-end', backgroundColor: 'rgba(0, 0, 0, 0.6)' },
  modal: {
    maxHeight: '80%',
    backgroundColor: colors.bg,
    borderTopLeftRadius: 16,
    borderTopRightRadius: 16,
    borderWidth: 1,
    borderColor: colors.border,
    padding: 20,
    paddingBottom: 36,
    gap: 14,
  },
  modalContent: { gap: 12 },
});
