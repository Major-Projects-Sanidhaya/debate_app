const assert = require('node:assert/strict');
const { test } = require('node:test');

const load = require('./load-ts.cjs');
const { encodeUtf8, parseAgentMessage } = load('api/fact-check.ts');

const parse = (value) => parseAgentMessage(encodeUtf8(JSON.stringify(value)));
const verdict = {
  type: 'verdict', request_id: 'r', match_id: 'm', claim: 'C', verdict: 'false',
  confidence: 'high', summary: 'S', sources: [{ title: 'T', url: 'https://t' }],
  speaker_stance: 'con', mode: 'on_demand', ts: 1,
};
const nuance = { ...verdict, depth: 'nuance', explanation: 'Because.', key_points: ['a', 'b'] };

test('messages without a depth are quick (older agents)', () => {
  assert.deepEqual(parse(verdict), { ...verdict, depth: 'quick', explanation: null, key_points: [] });
  const status = { type: 'fact_check_status', request_id: 'r', status: 'checking', target_stance: 'pro' };
  assert.equal(parse(status).depth, 'quick');
  assert.equal(parse({ type: 'fact_check_error', request_id: 'r', message: 'x' }).depth, 'quick');
});

test('nuance fields survive parsing, with up to six sources', () => {
  assert.deepEqual(parse(nuance), nuance);
  const sources = Array.from({ length: 6 }, (_, i) => ({ title: `${i}`, url: `https://${i}` }));
  assert.equal(parse({ ...nuance, sources }).sources.length, 6);
  const status = { type: 'fact_check_status', request_id: 'r', status: 'checking', target_stance: 'pro', depth: 'nuance' };
  assert.deepEqual(parse(status), status);
  const error = { type: 'fact_check_error', request_id: 'r', message: 'x', depth: 'nuance' };
  assert.deepEqual(parse(error), error);
});

test('malformed extras never lose the verdict or reach the UI', () => {
  for (const explanation of [undefined, null, 42, {}, ['x'], '  ']) {
    assert.equal(parse({ ...nuance, explanation }).explanation, null);
  }
  for (const key_points of [undefined, null, 'x', {}]) {
    assert.deepEqual(parse({ ...nuance, key_points }).key_points, []);
  }
  assert.deepEqual(parse({ ...nuance, key_points: ['a', 1, null, '', { b: 1 }] }).key_points, ['a']);
  for (const depth of ['deep', 1, null, {}]) {
    const parsed = parse({ ...nuance, depth });
    assert.deepEqual([parsed.depth, parsed.explanation, parsed.key_points], ['quick', null, []]);
  }
});

test('off-contract verdicts are still rejected', () => {
  for (const bad of [
    { ...nuance, verdict: 'maybe' }, { ...nuance, claim: 1 }, { ...nuance, summary: undefined },
    { ...nuance, speaker_stance: 'x' }, { ...nuance, type: 'nuance' },
  ]) {
    assert.equal(parse(bad), null);
  }
});
