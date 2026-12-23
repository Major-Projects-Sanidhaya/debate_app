import { router, useFocusEffect } from 'expo-router';
import { useCallback, useRef, useState } from 'react';
import { FlatList, Pressable, StyleSheet, Text, View } from 'react-native';

import { authed } from '@/api/authed';
import { api } from '@/api/client';
import type { DebateSummary } from '@/api/history';
import { Button, colors, Screen } from '@/components/ui';

export default function HistoryScreen() {
  const [debates, setDebates] = useState<DebateSummary[] | null>(null);
  const [nextBefore, setNextBefore] = useState<string | null>(null);
  const [error, setError] = useState(false);
  const [refreshing, setRefreshing] = useState(false);
  // Only the latest load may write its result: a refresh outdates a "more".
  const loadRef = useRef(0);
  const loadingMoreRef = useRef(false);

  const load = useCallback(async (before?: string) => {
    const id = ++loadRef.current;
    loadingMoreRef.current = before !== undefined;
    setError(false);
    try {
      const page = await authed((token) => api.listDebates(token, before));
      if (id !== loadRef.current) return;
      setDebates((shown) => (before && shown ? [...shown, ...page.debates] : page.debates));
      setNextBefore(page.next_before);
    } catch {
      if (id === loadRef.current) setError(true);
    } finally {
      if (id === loadRef.current) loadingMoreRef.current = false;
    }
  }, []);

  // On every visit, so a debate removed on the next screen is gone on return.
  useFocusEffect(
    useCallback(() => {
      void load();
      return () => {
        loadRef.current++;
      };
    }, [load]),
  );

  const refresh = async () => {
    setRefreshing(true);
    await load();
    setRefreshing(false);
  };

  return (
    <Screen style={styles.container}>
      <Text style={styles.heading}>History</Text>
      <Text style={styles.hint}>
        Transcripts of your debates. Your opponent has the same ones. Removing one here removes it
        for you only; it is deleted for good once you both remove it, when either of you deletes
        their account, or after 90 days.
      </Text>
      <FlatList
        style={styles.list}
        data={debates ?? []}
        keyExtractor={(d) => d.match_id}
        renderItem={({ item }) => <DebateRow debate={item} />}
        refreshing={refreshing}
        onRefresh={() => void refresh()}
        onEndReached={() => {
          if (nextBefore && !error && !loadingMoreRef.current) void load(nextBefore);
        }}
        ListEmptyComponent={
          error ? null : (
            <Text style={styles.empty}>
              {debates === null ? 'Loading…' : 'No debates yet. They appear here afterwards.'}
            </Text>
          )
        }
        ListFooterComponent={
          error ? (
            <View style={styles.error}>
              <Text style={styles.errorText}>Could not load your debates.</Text>
              <Button label="Retry" variant="secondary" onPress={() => void load()} />
            </View>
          ) : null
        }
      />
      <Button label="Back" variant="secondary" onPress={() => router.back()} />
    </Screen>
  );
}

function DebateRow({ debate }: { debate: DebateSummary }) {
  const pro = debate.your_stance === 'pro';
  const details = [
    debate.segment_count === 0 ? 'No transcript' : null,
    debate.fact_check_count > 0
      ? `${debate.fact_check_count} fact check${debate.fact_check_count === 1 ? '' : 's'}`
      : null,
    debate.analysis_status === 'done' ? 'Fallacy check done' : null,
    debate.analysis_status === 'pending' ? 'Fallacy check running…' : null,
  ].filter(Boolean);
  return (
    <Pressable
      style={({ pressed }) => [styles.row, pressed && { opacity: 0.75 }]}
      onPress={() =>
        router.push({ pathname: '/history/[matchId]', params: { matchId: debate.match_id } })
      }
    >
      <View style={styles.rowTop}>
        <Text style={styles.topic}>{debate.topic.title}</Text>
        <Text style={{ color: pro ? colors.pro : colors.con, fontWeight: '700' }}>
          {pro ? 'PRO' : 'CON'}
        </Text>
      </View>
      <Text style={styles.meta}>
        {[new Date(debate.started_at).toLocaleString(), ...details].join(' · ')}
      </Text>
    </Pressable>
  );
}

const styles = StyleSheet.create({
  container: { padding: 20, gap: 12 },
  heading: { color: colors.text, fontSize: 28, fontWeight: '800' },
  hint: { color: colors.textDim, fontSize: 13, lineHeight: 19 },
  list: { flex: 1 },
  empty: { color: colors.textDim, textAlign: 'center', padding: 24 },
  error: { alignItems: 'center', gap: 12, padding: 20 },
  errorText: { color: colors.danger },
  row: {
    backgroundColor: colors.surface,
    borderRadius: 12,
    borderWidth: 1,
    borderColor: colors.border,
    padding: 14,
    marginBottom: 8,
    gap: 4,
  },
  rowTop: { flexDirection: 'row', justifyContent: 'space-between', gap: 10 },
  topic: { color: colors.text, fontSize: 16, fontWeight: '600', flex: 1 },
  meta: { color: colors.textDim, fontSize: 13 },
});
