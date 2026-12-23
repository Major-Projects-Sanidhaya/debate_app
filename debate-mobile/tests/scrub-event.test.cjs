const assert = require('node:assert/strict');
const { test } = require('node:test');

const load = require('./load-ts.cjs');
const { createRepeatFilter, scrubEvent } = load('lib/scrub-event.ts');

const MATCH = '0b7c3c1e-5f0a-4c55-9d6e-2f3a4b5c6d7e';
const SECRET = 'Gun deaths reached 48,000 in 2022';

const event = (overrides = {}) => ({
  event_id: 'e',
  release: 'debate-mobile@1.0.0',
  message: SECRET,
  user: { id: 'device-1', ip_address: '{{auto}}' },
  request: { url: `https://x/?token=${SECRET}` },
  breadcrumbs: [{ message: SECRET }],
  extra: { claim: SECRET },
  contexts: { device: { name: 'device-1' }, app: { device_app_hash: 'device-1' } },
  server_name: 'device-1',
  tags: { match_id: MATCH, claim: SECRET },
  exception: {
    values: [
      {
        type: 'SyntaxError',
        value: `Unexpected token in "${SECRET}"`,
        mechanism: { type: 'onerror', handled: false, data: { claim: SECRET } },
        stacktrace: { frames: [{ filename: 'app:///a.js', lineno: 3, colno: 7, vars: { SECRET } }] },
      },
    ],
  },
  ...overrides,
});

test('reports keep where and what kind, never what was said or on which device', () => {
  const out = scrubEvent(event(), { status: 503 });
  const sent = JSON.stringify(out);
  assert.ok(!sent.includes(SECRET));
  assert.ok(!sent.includes('device-1'));
  assert.deepEqual(out.tags, { service: 'debate-mobile', match_id: MATCH, http_status: 503 });
  assert.equal(out.release, 'debate-mobile@1.0.0');
  assert.equal(out.exception.values[0].type, 'SyntaxError');
  assert.equal(out.exception.values[0].stacktrace.frames[0].lineno, 3);
});

test('a match_id that is not an id is dropped, and so is a bare message', () => {
  const out = scrubEvent(event({ tags: { match_id: SECRET }, exception: undefined }));
  assert.deepEqual(out.tags, { service: 'debate-mobile' });
  assert.ok(!JSON.stringify(out).includes(SECRET));
});

test('an error is sent once per app start', () => {
  const isNew = createRepeatFilter(2);
  const at = (lineno) =>
    event({ exception: { values: [{ type: 'E', stacktrace: { frames: [{ lineno }] } }] } });
  assert.deepEqual([at(1), at(1), at(2), at(3)].map(isNew), [true, false, true, false]);
});
