import { ApiError } from '@/api/client';

export type Provider = 'apple' | 'google';

export const PROVIDER_NAMES: Record<Provider, string> = { apple: 'Apple', google: 'Google' };

/** Body of POST /auth/sign-in. */
export interface SignInBody {
  provider: Provider;
  id_token: string;
  /** The original; the provider was given its SHA-256. */
  nonce?: string;
  authorization_code?: string;
}

export interface Me {
  user_id: string;
  providers: Provider[];
}

/** What to tell the user when POST /auth/sign-in fails. */
export function signInErrorText(err: unknown, provider: Provider): string {
  const name = PROVIDER_NAMES[provider];
  if (err instanceof ApiError) {
    if (err.status === 403) return 'That account is suspended.';
    if (err.status === 409) {
      return (
        `This ${name} sign-in can’t be added: it belongs to another account, or you already ` +
        `have a different ${name} sign-in. To switch accounts, sign out first.`
      );
    }
    if (err.status === 503) return `Sign-in with ${name} is not available right now.`;
  }
  return `Could not sign in with ${name}. Try again.`;
}

export const DELETE_ACCOUNT_WARNING =
  'This erases your sign-ins and every debate you took part in: transcripts, fact checks and ' +
  'fallacy checks, also from your opponents’ histories. It cannot be undone.';
