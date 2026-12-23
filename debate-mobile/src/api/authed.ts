import { ApiError, isSuspendedError } from '@/api/client';
import { useAuthStore } from '@/state/auth-store';

/**
 * Runs an authed request with the stored token. An expired one is renewed once,
 * silently; a ban switches the app to the Suspended screen. Other errors, and
 * those two if they can't be resolved, are thrown.
 */
export async function authed<T>(call: (token: string) => Promise<T>): Promise<T> {
  const { token, reauth, suspend } = useAuthStore.getState();
  try {
    return await call(token ?? '');
  } catch (err) {
    if (isSuspendedError(err)) suspend();
    if (!(err instanceof ApiError) || err.status !== 401) throw err;
    const fresh = await reauth();
    if (!fresh) throw err;
    return call(fresh);
  }
}
