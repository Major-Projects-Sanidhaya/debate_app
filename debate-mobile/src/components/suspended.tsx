import { useState } from 'react';
import { Alert, Linking, StyleSheet, Text } from 'react-native';

import { DELETE_ACCOUNT_WARNING } from '@/api/account';
import { api } from '@/api/client';
import { Button, colors, Screen } from '@/components/ui';
import { useAuthStore } from '@/state/auth-store';

// TODO: replace with the real support address before launch.
const SUPPORT_EMAIL = 'support@example.com';

/**
 * Terminal state: rendered instead of the whole app once the server says
 * account_suspended, so a banned device cannot reach matchmaking at all.
 */
export function Suspended() {
  const mailto = `mailto:${SUPPORT_EMAIL}?subject=${encodeURIComponent('Debate account suspension appeal')}`;
  const deviceId = useAuthStore((s) => s.deviceId);
  const [deletion, setDeletion] = useState<'idle' | 'busy' | 'done' | 'failed'>('idle');

  // The App Store requires deletion to work here too. It does not lift the ban, so
  // the device keeps its id and this screen stays.
  const remove = async () => {
    if (!deviceId) return;
    setDeletion('busy');
    try {
      await api.deleteAccount(deviceId);
      setDeletion('done');
    } catch {
      setDeletion('failed');
    }
  };
  const confirmDelete = () =>
    Alert.alert('Delete your account?', `${DELETE_ACCOUNT_WARNING} The suspension stays.`, [
      { text: 'Cancel', style: 'cancel' },
      { text: 'Delete account', style: 'destructive', onPress: () => void remove() },
    ]);

  return (
    <Screen style={styles.screen}>
      <Text style={styles.title}>Account suspended</Text>
      <Text style={styles.copy}>
        This account can no longer join debates. Suspensions come from reports by other
        participants or from our automated safety review.
      </Text>
      <Text style={styles.copy}>
        If you believe this was a mistake, you can contact support and we will take another look.
      </Text>
      <Button
        label="Contact support"
        variant="secondary"
        onPress={() => void Linking.openURL(mailto).catch(() => {})}
      />
      <Text style={styles.fineprint}>{SUPPORT_EMAIL}</Text>
      {deletion === 'done' ? (
        <Text style={styles.copy}>Your account and your debates have been deleted.</Text>
      ) : (
        <Button
          label="Delete account"
          variant="danger"
          loading={deletion === 'busy'}
          onPress={confirmDelete}
        />
      )}
      {deletion === 'failed' ? (
        <Text style={styles.copy}>That did not work. Check your connection and try again.</Text>
      ) : null}
    </Screen>
  );
}

const styles = StyleSheet.create({
  screen: { justifyContent: 'center', padding: 28, gap: 16 },
  title: { color: colors.text, fontSize: 30, fontWeight: '800' },
  copy: { color: colors.textDim, fontSize: 16, lineHeight: 24 },
  fineprint: { color: colors.textDim, fontSize: 13, textAlign: 'center' },
});
