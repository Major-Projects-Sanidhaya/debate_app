const assert = require('node:assert/strict');
const { test } = require('node:test');

const load = require('./load-ts.cjs');
const { buildTimeline, fallacyLabel, highlightSegments, toPlainText } = load('api/history.ts');

const seg = (seq, stance, text) => ({ seq, stance, text, start_ms: 0, end_ms: 1 });
const segments = [
  seg(1, 'pro', 'We need checks.'),
  seg(2, 'con', 'So you want to  ban'),
  seg(3, 'pro', 'No.'),
  seg(4, 'con', 'every gun. My uncle is fine.'),
  seg(5, 'con', 'Every gun.'),
];
const finding = (over) => ({
  speaker_stance: 'con', segment_seqs: [4], quote: 'My uncle is fine.', fallacy: 'anecdotal',
  explanation: 'One case.', confidence: 'low', charitable_reading: 'Risk is small.', ...over,
});
const check = (id, after_seq, over) => ({
  id, after_seq, speaker_stance: 'con', mode: 'on_demand', depth: 'quick', claim: `claim ${id}`,
  verdict: 'false', confidence: 'high', summary: 'No.', sources: [{ title: 'T', url: 'https://t' }],
  explanation: null, key_points: null, ...over,
});
const debate = {
  match_id: 'm', topic: { id: 1, title: 'Guns' }, your_stance: 'pro',
  started_at: '2026-12-23T10:00:00Z', ended_at: null, segment_count: 5, fact_check_count: 3,
  analysis_status: 'none', segments, fact_checks: [check('a', 2), check('b', null), check('c', 99)],
};
const marked = (parts) => parts.filter((p) => p.finding !== null).map((p) => [p.text, p.finding]);

test('verdicts sit after their segment and none is lost', () => {
  assert.deepEqual(
    buildTimeline(debate).map((i) => i.key),
    ['b', 's1', 's2', 'a', 's3', 's4', 's5', 'c'],
  );
});

test('highlights a quote and keeps the text intact', () => {
  const parts = highlightSegments(segments, [finding()]);
  assert.deepEqual(marked(parts.get(4)), [['My uncle is fine.', 0]]);
  for (const s of segments) assert.equal(parts.get(s.seq).map((p) => p.text).join(''), s.text);
});

test('a quote over several segments is highlighted in each, whitespace collapsed', () => {
  const quote = 'So you want to ban every gun.';
  const parts = highlightSegments(segments, [finding({ quote, segment_seqs: [1, 2, 4] })]);
  assert.equal(marked(parts.get(2)).map(([t]) => t).join(''), 'So you want to ban');
  assert.deepEqual(marked(parts.get(4)), [['every gun.', 0]]);
  assert.deepEqual([marked(parts.get(1)), marked(parts.get(3)), marked(parts.get(5))], [[], [], []]);
});

test('a quote that is not in its segments highlights nothing', () => {
  for (const over of [{ quote: 'nope' }, { quote: '' }, { segment_seqs: [2] }, { speaker_stance: 'pro' }]) {
    const parts = highlightSegments(segments, [finding(over)]);
    assert.deepEqual([...parts.values()].flatMap(marked), []);
  }
});

test('overlapping findings: the first keeps the shared text, the second the rest', () => {
  const parts = highlightSegments(segments, [finding(), finding({ quote: 'gun. My uncle' })]);
  assert.deepEqual(marked(parts.get(4)), [['gun. ', 1], ['My uncle is fine.', 0]]);
});

test('fallacy labels', () => {
  assert.equal(fallacyLabel('slippery_slope'), 'Slippery slope');
  assert.equal(fallacyLabel('ad_hominem'), 'Ad hominem');
});

test('plain text has speech, verdicts and the analysis', () => {
  const text = toPlainText(debate, null);
  assert.match(text, /^Debate: Guns\n/);
  assert.match(text, /CON: So you want to {2}ban\n {2}\[Fact check, CON: “claim a” FALSE/);
  assert.match(text, /T: https:\/\/t/);
  assert.doesNotMatch(text, /FALLACY/);
  const speaker = { summary: 'Sum.', strongest_argument: 'Arg.' };
  const summary = { pro: speaker, con: speaker };
  assert.match(toPlainText(debate, { findings: [finding()], summary }), /Anecdotal evidence \(low/);
  assert.match(toPlainText(debate, { findings: [], summary }), /No fallacies found\./);
});
