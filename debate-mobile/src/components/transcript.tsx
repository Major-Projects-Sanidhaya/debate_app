import { memo, useRef, useState } from 'react';
import {
  FlatList,
  Pressable,
  StyleSheet,
  Text,
  View,
  type NativeScrollEvent,
  type NativeSyntheticEvent,
} from 'react-native';

import type { TranscriptLine } from '@/api/transcript';
import type { Stance } from '@/api/types';
import { colors } from '@/components/ui';
import { useTranscript } from '@/hooks/use-transcript';

const AT_BOTTOM_PX = 24;

const Line = memo(function Line({ line, mine }: { line: TranscriptLine; mine: boolean }) {
  return (
    <Text style={[styles.line, !line.final && styles.interim]}>
      <Text style={{ color: line.stance === 'pro' ? colors.pro : colors.con, fontWeight: '700' }}>
        {mine ? 'You' : 'Opponent'}
      </Text>
      {'  '}
      {line.text}
    </Text>
  );
});

/**
 * Live captions for both speakers. Owns the transcript subscription so frequent
 * interim updates re-render only this panel; `hidden` keeps it listening.
 */
export function TranscriptPanel({ yourStance, hidden }: { yourStance: Stance; hidden: boolean }) {
  const lines = useTranscript();
  const [open, setOpen] = useState(true);
  const listRef = useRef<FlatList<TranscriptLine>>(null);
  // Follow new lines until the user scrolls up; scrolling back down resumes.
  const following = useRef(true);

  const onScroll = (event: NativeSyntheticEvent<NativeScrollEvent>) => {
    const { contentOffset, contentSize, layoutMeasurement } = event.nativeEvent;
    following.current =
      contentSize.height - layoutMeasurement.height - contentOffset.y < AT_BOTTOM_PX;
  };
  const follow = () => {
    if (following.current) listRef.current?.scrollToEnd({ animated: false });
  };

  if (hidden) return null;
  return (
    <View>
      {open ? (
        <View style={styles.body}>
          <FlatList
            ref={listRef}
            data={lines}
            keyExtractor={(line) => String(line.seq)}
            renderItem={({ item }) => <Line line={item} mine={item.stance === yourStance} />}
            onScroll={onScroll}
            scrollEventThrottle={16}
            onContentSizeChange={follow}
            onLayout={follow}
            ListEmptyComponent={<Text style={styles.empty}>Captions appear as you talk.</Text>}
          />
        </View>
      ) : null}
      <Pressable
        style={styles.handle}
        onPress={() => {
          following.current = true; // reopening starts at the latest line
          setOpen((o) => !o);
        }}
      >
        <Text style={styles.handleText}>Transcript {open ? '▾' : '▴'}</Text>
      </Pressable>
    </View>
  );
}

const styles = StyleSheet.create({
  body: {
    maxHeight: 150,
    backgroundColor: 'rgba(13, 17, 23, 0.82)',
    borderRadius: 14,
    borderWidth: 1,
    borderColor: colors.border,
    padding: 10,
    marginBottom: 4,
  },
  line: { color: colors.text, fontSize: 14, lineHeight: 20, marginBottom: 4 },
  interim: { opacity: 0.55 },
  empty: { color: colors.textDim, fontSize: 13, textAlign: 'center' },
  handle: {
    alignSelf: 'center',
    paddingVertical: 6,
    paddingHorizontal: 16,
    borderRadius: 999,
    backgroundColor: 'rgba(22, 27, 34, 0.9)',
    borderWidth: 1,
    borderColor: colors.border,
  },
  handleText: { color: colors.text, fontSize: 13, fontWeight: '600' },
});
