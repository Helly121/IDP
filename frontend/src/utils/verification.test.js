import test from 'node:test';
import assert from 'node:assert/strict';

import {
  classifyRiskTier,
  getCheckedInvariantCount,
  parseRiskScore,
  sortPendingActions,
} from './verification.js';

test('sorts scored approvals by descending risk then created_at', () => {
  const actions = [
    { id: 'legacy', risk_score: null, created_at: '2026-12-08T12:00:00Z' },
    { id: 'older', risk_score: 50, created_at: '2026-12-07T12:00:00Z' },
    { id: 'newer', risk_score: 50, created_at: '2026-12-08T11:00:00Z' },
    { id: 'highest', risk_score: 90, created_at: '2026-12-01T12:00:00Z' },
  ];
  const sorted = sortPendingActions(actions);
  assert.deepEqual(sorted.map((item) => item.id), ['highest', 'newer', 'older', 'legacy']);
  assert.equal(actions[0].id, 'legacy', 'sorting must not mutate backend records');
});

test('legacy and malformed risk scores are handled safely', () => {
  assert.equal(parseRiskScore(null), null);
  assert.equal(parseRiskScore('not-a-score'), null);
  assert.equal(classifyRiskTier(null, null), null);
  assert.equal(classifyRiskTier(18, null), 'LOW');
  assert.equal(classifyRiskTier(99, 'CRITICAL'), 'CRITICAL');
});

test('checked invariant count uses backend metadata rather than violations', () => {
  assert.equal(getCheckedInvariantCount({ checks: { one: true, two: false } }), 2);
  assert.equal(getCheckedInvariantCount({ checked_invariants: 7, violations: [] }), 7);
  assert.equal(getCheckedInvariantCount({ violations: [{}] }), null);
  assert.equal(getCheckedInvariantCount({}), null);
});
