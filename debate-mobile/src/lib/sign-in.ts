import {
  GoogleSignin,
  isErrorWithCode,
  isSuccessResponse,
  statusCodes,
} from '@react-native-google-signin/google-signin';
import * as AppleAuthentication from 'expo-apple-authentication';
import * as Crypto from 'expo-crypto';
import { Platform } from 'react-native';

import type { SignInBody } from '@/api/account';

const GOOGLE_WEB_CLIENT_ID = process.env.EXPO_PUBLIC_GOOGLE_WEB_CLIENT_ID;
const GOOGLE_IOS_CLIENT_ID = process.env.EXPO_PUBLIC_GOOGLE_IOS_CLIENT_ID;

// The App Store requires an equivalent, more private option next to Google (guideline
// 4.8). On iOS that is Sign in with Apple, so never offer Google there without it.
export const appleAvailable = (): Promise<boolean> =>
  Platform.OS === 'ios' ? AppleAuthentication.isAvailableAsync() : Promise.resolve(false);

export const googleAvailable =
  (Platform.OS === 'android' && !!GOOGLE_WEB_CLIENT_ID) ||
  (Platform.OS === 'ios' && !!GOOGLE_WEB_CLIENT_ID && !!GOOGLE_IOS_CLIENT_ID);

if (googleAvailable) {
  GoogleSignin.configure({
    webClientId: GOOGLE_WEB_CLIENT_ID,
    iosClientId: GOOGLE_IOS_CLIENT_ID,
  });
}

/** Resolves to null if the user backs out. */
export async function askApple(): Promise<SignInBody | null> {
  const nonce = Crypto.randomUUID();
  try {
    // No scopes: the app has no use for a name or an email address.
    const credential = await AppleAuthentication.signInAsync({
      nonce: await Crypto.digestStringAsync(Crypto.CryptoDigestAlgorithm.SHA256, nonce),
    });
    if (!credential.identityToken) throw new Error('Apple returned no identity token');
    return {
      provider: 'apple',
      id_token: credential.identityToken,
      nonce,
      authorization_code: credential.authorizationCode ?? undefined,
    };
  } catch (err) {
    if ((err as { code?: string })?.code === 'ERR_REQUEST_CANCELED') return null;
    throw err;
  }
}

/** Resolves to null if the user backs out. */
export async function askGoogle(): Promise<SignInBody | null> {
  try {
    await GoogleSignin.hasPlayServices();
    const response = await GoogleSignin.signIn();
    if (!isSuccessResponse(response)) return null;
    if (!response.data.idToken) throw new Error('Google returned no ID token');
    return { provider: 'google', id_token: response.data.idToken };
  } catch (err) {
    if (isErrorWithCode(err) && err.code === statusCodes.IN_PROGRESS) return null;
    throw err;
  }
}

/** Best effort: makes Google ask which account to use next time. */
export async function forgetGoogle({ revoke }: { revoke: boolean }): Promise<void> {
  if (!googleAvailable) return;
  try {
    if (revoke) {
      await GoogleSignin.signInSilently(); // restores the session after an app restart
      await GoogleSignin.revokeAccess();
    }
    await GoogleSignin.signOut();
  } catch {
    // Not signed in with Google, or offline.
  }
}
