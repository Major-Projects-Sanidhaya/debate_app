import { GoogleSigninButton } from '@react-native-google-signin/google-signin';
import {
  AppleAuthenticationButton,
  AppleAuthenticationButtonStyle,
  AppleAuthenticationButtonType,
} from 'expo-apple-authentication';
import { router } from 'expo-router';
import { useCallback, useEffect, useState } from 'react';
import { ActivityIndicator, Alert, ScrollView, StyleSheet, Text, View } from 'react-native';

import {
  DELETE_ACCOUNT_WARNING,
  PROVIDER_NAMES,
  signInErrorText,
  type Provider,
  type SignInBody,
} from '@/api/account';
import { authed } from '@/api/authed';
import { api } from '@/api/client';
import { Button, colors, Screen } from '@/components/ui';
import { appleAvailable, askApple, askGoogle, forgetGoogle, googleAvailable } from '@/lib/sign-in';
import { useAuthStore } from '@/state/auth-store';

export default function AccountScreen() {
  const [linked, setLinked] = useState<Provider[] | null>(null);
  const [apple, setApple] = useState(false);
  const [busy, setBusy] = useState(false);
  const [notice, setNotice] = useState<string | null>(null);

  const load = useCallback(async () => {
    setNotice(null);
    try {
      setLinked((await authed(api.getMe)).providers);
    } catch {
      setNotice('Could not load your account.');
    }
  }, []);

  useEffect(() => {
    void load();
    appleAvailable().then(setApple, () => {});
  }, [load]);

  const signIn = async (provider: Provider, ask: () => Promise<SignInBody | null>) => {
    if (busy) return;
    setBusy(true);
    setNotice(null);
    try {
      const body = await ask();
      if (!body) return;
      const auth = await authed((token) => api.signIn(token, body));
      await useAuthStore.getState().adopt(auth);
      await load();
    } catch (err) {
      if (provider === 'google') await forgetGoogle({ revoke: false });
      setNotice(signInErrorText(err, provider));
    } finally {
      setBusy(false);
    }
  };

  /** Ends the session on the server, then starts over on this device as someone new. */
  const leave = async (call: (deviceId: string) => Promise<void>, revoke: boolean) => {
    const { deviceId, startOver } = useAuthStore.getState();
    if (!deviceId) return;
    setBusy(true);
    setNotice(null);
    try {
      await call(deviceId);
    } catch {
      setNotice('That did not work. Check your connection and try again.');
      setBusy(false);
      return;
    }
    await forgetGoogle({ revoke });
    router.dismissTo('/');
    await startOver();
  };

  const confirmSignOut = () =>
    Alert.alert('Sign out?', 'Your debates stay in your account. Sign in again to see them.', [
      { text: 'Cancel', style: 'cancel' },
      { text: 'Sign out', onPress: () => void leave(api.signOut, false) },
    ]);

  const confirmDelete = () =>
    Alert.alert('Delete your account?', DELETE_ACCOUNT_WARNING, [
      { text: 'Cancel', style: 'cancel' },
      {
        text: 'Delete account',
        style: 'destructive',
        onPress: () => void leave(api.deleteAccount, true),
      },
    ]);

  const signedIn = !!linked?.length;
  const showApple = apple && !linked?.includes('apple');
  const showGoogle = googleAvailable && !linked?.includes('google');
  return (
    <Screen style={styles.container}>
      <Text style={styles.heading}>Account</Text>
      <ScrollView style={styles.scroll} contentContainerStyle={styles.content}>
        {linked === null ? (
          notice ? (
            <Button label="Retry" variant="secondary" onPress={() => void load()} />
          ) : (
            <ActivityIndicator color={colors.accent} />
          )
        ) : (
          <>
            <Text style={styles.status}>
              {signedIn
                ? `Signed in with ${linked.map((p) => PROVIDER_NAMES[p]).join(' and ')}`
                : 'You are not signed in'}
            </Text>
            <Text style={styles.copy}>
              {signedIn
                ? 'Your debate history is in your account. Sign in on another device to see it there.'
                : 'Your debate history is tied to this device and can be lost if you remove the app.' +
                  (showApple || showGoogle
                    ? ' Sign in to keep it and see it on other devices. Debates you already had ' +
                      'here are added to your account. Signing in is optional.'
                    : '')}
            </Text>
            {showApple || showGoogle ? (
              <View style={[styles.providers, busy && { opacity: 0.4 }]}>
                {signedIn ? <Text style={styles.copy}>Add another way to sign in:</Text> : null}
                {showApple ? (
                  <AppleAuthenticationButton
                    buttonType={AppleAuthenticationButtonType.CONTINUE}
                    buttonStyle={AppleAuthenticationButtonStyle.WHITE}
                    cornerRadius={6}
                    style={styles.providerButton}
                    onPress={() => void signIn('apple', askApple)}
                  />
                ) : null}
                {showGoogle ? (
                  <GoogleSigninButton
                    size={GoogleSigninButton.Size.Wide}
                    color={GoogleSigninButton.Color.Light}
                    style={styles.providerButton}
                    disabled={busy}
                    onPress={() => void signIn('google', askGoogle)}
                  />
                ) : null}
                <Text style={styles.fineprint}>
                  We only receive an anonymous ID and store no name or email address.
                </Text>
              </View>
            ) : null}
            {signedIn ? (
              <Button
                label="Sign out"
                variant="secondary"
                disabled={busy}
                onPress={confirmSignOut}
              />
            ) : null}
          </>
        )}
        {notice ? <Text style={styles.notice}>{notice}</Text> : null}

        <View style={styles.danger}>
          <Text style={styles.status}>Delete account</Text>
          <Text style={styles.copy}>{DELETE_ACCOUNT_WARNING}</Text>
          <Text style={styles.copy}>
            We keep an anonymous record of which debates took place, and of reports and safety
            flags. Your words are removed from it, except excerpts flagged for child safety. If you are banned, we also keep a scrambled code that
            recognizes this device and your sign-ins. Working copies of recent debates expire
            within 24 hours.
          </Text>
          <Button label="Delete account" variant="danger" loading={busy} onPress={confirmDelete} />
        </View>
      </ScrollView>
      <Button label="Back" variant="secondary" onPress={() => router.back()} />
    </Screen>
  );
}

const styles = StyleSheet.create({
  container: { padding: 20, gap: 12 },
  heading: { color: colors.text, fontSize: 28, fontWeight: '800' },
  scroll: { flex: 1 },
  content: { gap: 14, paddingBottom: 16 },
  status: { color: colors.text, fontSize: 17, fontWeight: '700' },
  copy: { color: colors.textDim, fontSize: 14, lineHeight: 21 },
  providers: { gap: 12, alignItems: 'center' },
  providerButton: { width: 312, height: 48 },
  fineprint: { color: colors.textDim, fontSize: 12, textAlign: 'center' },
  notice: { color: colors.danger, fontSize: 14 },
  danger: {
    gap: 10,
    marginTop: 12,
    paddingTop: 18,
    borderTopWidth: StyleSheet.hairlineWidth,
    borderTopColor: colors.border,
  },
});
