const assert = require('node:assert/strict');
const { test } = require('node:test');

const load = require('./load-ts.cjs');
const { mergeLines, parseTranscriptMessage, syncCursor } = load('api/transcript.ts');
const { encodeUtf8, parseAgentMessage } = load('api/fact-check.ts');

const line = (seq, overrides = {}) => ({
  seq, stance: 'pro', text: `line ${seq}`, final: true, start_ms: 0, end_ms: 10, ...overrides,
});
const parse = (value) => parseTranscriptMessage(encodeUtf8(JSON.stringify(value)));
const seqs = (lines) => lines.map((l) => l.seq);

test('parses segments and batches', () => {
  assert.deepEqual(parse({ type: 'segment', ...line(1, { text: 'café 🙂' }) }), {
    type: 'segment', lines: [line(1, { text: 'café 🙂' })],
  });
  assert.deepEqual(parse({ type: 'segment_batch', segments: [line(1), line(2)] }), {
    type: 'segment_batch', lines: [line(1), line(2)],
  });
  assert.deepEqual(parse({ type: 'segment_batch', segments: [] }), {
    type: 'segment_batch', lines: [],
  });
});

test('ignores off-contract payloads', () => {
  const good = { type: 'segment', ...line(1) };
  for (const bad of [
    null, 7, 'text', [], {}, { type: 'agent_ready' }, { type: 'constructor' }, line(1),
    { ...good, seq: '1' }, { ...good, seq: 1.5 }, { ...good, seq: -1 }, { ...good, seq: null },
    { ...good, stance: 'judge' }, { ...good, stance: undefined },
    { ...good, text: 42 }, { ...good, text: undefined },
    { ...good, final: 'true' }, { ...good, final: undefined },
    { ...good, start_ms: '0' }, { ...good, end_ms: undefined },
    { type: 'segment_batch' }, { type: 'segment_batch', segments: 'x' },
  ]) {
    assert.equal(parse(bad), null, JSON.stringify(bad));
  }
  assert.equal(parseTranscriptMessage(encodeUtf8('{not json')), null);
  assert.equal(parseTranscriptMessage(Uint8Array.from([0xff, 0xfe, 0x00])), null);
});

test('keeps the good lines of a batch, finals only', () => {
  const segments = [line(1), null, { seq: 2 }, line(3, { final: false }), line(4)];
  assert.deepEqual(seqs(parse({ type: 'segment_batch', segments }).lines), [1, 4]);
});

test('the fact-check parser ignores transcript messages', () => {
  const payload = encodeUtf8(JSON.stringify({ type: 'segment', ...line(1) }));
  assert.equal(parseAgentMessage(payload), null);
});

test('a final replaces its interim and later interims cannot undo it', () => {
  const interim = line(1, { text: 'gun', final: false });
  let lines = mergeLines([], [interim]);
  lines = mergeLines(lines, [line(1, { text: 'Gun deaths rose.' })]);
  assert.deepEqual(lines, [line(1, { text: 'Gun deaths rose.' })]);
  assert.equal(mergeLines(lines, [interim]), lines);
});

test('out-of-order interims are dropped', () => {
  const lines = mergeLines([], [line(1, { text: 'gun deaths', final: false, end_ms: 20 })]);
  assert.equal(mergeLines(lines, [line(1, { text: 'gun', final: false, end_ms: 10 })]), lines);
  const later = mergeLines([], [line(2)]);
  assert.equal(mergeLines(later, [line(1, { final: false })]), later);
});

test('orders by seq and drops abandoned interims of the same speaker only', () => {
  let lines = mergeLines([], [
    line(1, { final: false }), line(2, { stance: 'con', final: false }), line(4),
  ]);
  assert.deepEqual(seqs(lines), [2, 4]);
  lines = mergeLines(lines, [line(3, { stance: 'con' }), line(1)]);
  assert.deepEqual(seqs(lines), [1, 3, 4]);
});

test('a replayed batch adds no duplicates', () => {
  const lines = mergeLines([], [line(1), line(3)]);
  assert.deepEqual(seqs(mergeLines(lines, [line(1), line(2), line(3)])), [1, 2, 3]);
  assert.equal(mergeLines(lines, [line(1), line(3)]), lines);
});

test('syncCursor stops at the first missing final', () => {
  assert.equal(syncCursor([]), 0);
  assert.equal(syncCursor([line(1), line(2), line(4)]), 2);
  assert.equal(syncCursor([line(1), line(2, { final: false }), line(3)]), 1);
  assert.equal(syncCursor([line(2)]), 0);
});
