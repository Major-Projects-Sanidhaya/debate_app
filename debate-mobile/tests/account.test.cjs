const assert = require('node:assert/strict');
const { test } = require('node:test');

const load = require('./load-ts.cjs');
const { signInErrorText } = load('api/account.ts');
const { api, ApiError, isSuspendedError } = load('api/client.ts');

test('account requests match the contract', async (t) => {
  const calls = [];
  t.mock.method(globalThis, 'fetch', async (url, init) => {
    calls.push([init.method, new URL(url).pathname, init.headers.Authorization, init.body]);
    return new Response(null, { status: 204 });
  });
  const body = { provider: 'apple', id_token: 'i', nonce: 'n', authorization_code: 'c' };
  await api.signIn('tok', body);
  await api.signOut('dev');
  await api.deleteAccount('dev');
  assert.deepEqual(calls, [
    ['POST', '/auth/sign-in', 'Bearer tok', JSON.stringify(body)],
    ['POST', '/auth/sign-out', undefined, '{"device_id":"dev"}'],
    ['POST', '/auth/delete-account', undefined, '{"device_id":"dev"}'],
  ]);
});

test('a suspended other account does not suspend this device', () => {
  const err = new ApiError(403, 'that account is suspended');
  assert.equal(isSuspendedError(err), false);
  assert.match(signInErrorText(err, 'apple'), /suspended/);
});

test('sign-in errors are explained', () => {
  assert.match(signInErrorText(new ApiError(409, 'x'), 'google'), /Google.*sign out first/);
  assert.match(signInErrorText(new ApiError(503, 'x'), 'apple'), /not available/);
  assert.match(signInErrorText(new Error('boom'), 'apple'), /Could not sign in with Apple/);
});
