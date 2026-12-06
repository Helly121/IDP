import { test, describe } from 'node:test';
import assert from 'node:assert/strict';
import {
  DEFAULT_INVARIANT_COUNT,
  formatVerificationHeadline,
  getCheckedInvariantCount,
  getRiskTierMeta,
  getVerificationStatus,
  normalizeImpactPath,
  normalizeViolation,
  resolveRiskTier,
  sortPendingActionsByRisk,
} from './verificationHelpers.js';

describe('verificationHelpers', () => {
  describe('risk tier and verification badges', () => {
    test('maps all four risk tiers to display labels', () => {
      assert.equal(getRiskTierMeta('LOW').label, 'Low Risk');
      assert.equal(getRiskTierMeta('MEDIUM').label, 'Medium Risk');
      assert.equal(getRiskTierMeta('HIGH').label, 'High Risk');
      assert.equal(getRiskTierMeta('CRITICAL').label, 'Critical Risk');

      assert.equal(resolveRiskTier({ risk_score: 12 }), 'LOW');
      assert.equal(resolveRiskTier({ risk_score: 35 }), 'MEDIUM');
      assert.equal(resolveRiskTier({ risk_score: 65 }), 'HIGH');
      assert.equal(resolveRiskTier({ risk_score: 92 }), 'CRITICAL');
      assert.equal(resolveRiskTier({ risk_score: null }), null);
    });

    test('distinguishes SAT Verified, UNSAT, and legacy Unverified records', () => {
      assert.equal(
        getVerificationStatus({ verification_report: { sat: true } }).label,
        'SAT Verified',
      );
      assert.equal(
        getVerificationStatus({ verification_report: { sat: false } }).label,
        'UNSAT',
      );
      assert.equal(
        getVerificationStatus({ verification_report: null }).label,
        'Unverified',
      );
      assert.equal(
        getVerificationStatus({}).label,
        'Unverified',
      );
    });

    test('uses checked invariant metadata without inferring from violations length', () => {
      assert.equal(
        getCheckedInvariantCount({ sat: true, violations: [], checked_invariants: 7 }),
        7,
      );
      assert.equal(
        getCheckedInvariantCount({ sat: true, violations: [] }),
        DEFAULT_INVARIANT_COUNT,
      );
      assert.equal(
        getCheckedInvariantCount({ sat: false, invariants_checked: 9, violations: [{ rule_id: 'R1' }] }),
        9,
      );
      assert.equal(getCheckedInvariantCount(null), null);
    });
  });

  describe('pending approval sorting', () => {
    test('sorts by risk_score desc, created_at desc, and puts null risk_score last without mutating input', () => {
      const legacyOld = { id: 'legacy-old', risk_score: null, created_at: '2026-12-06T10:00:00Z' };
      const legacyNew = { id: 'legacy-new', risk_score: null, created_at: '2026-12-06T12:00:00Z' };
      const medOlder = { id: 'med-older', risk_score: 35, created_at: '2026-12-06T09:00:00Z' };
      const medNewer = { id: 'med-newer', risk_score: 35, created_at: '2026-12-06T11:00:00Z' };
      const crit = { id: 'crit', risk_score: 88, created_at: '2026-12-06T08:00:00Z' };

      const input = [legacyOld, medOlder, legacyNew, crit, medNewer];
      const sorted = sortPendingActionsByRisk(input);

      assert.deepEqual(
        sorted.map((x) => x.id),
        ['crit', 'med-newer', 'med-older', 'legacy-new', 'legacy-old'],
      );
      assert.deepEqual(
        input.map((x) => x.id),
        ['legacy-old', 'med-older', 'legacy-new', 'crit', 'med-newer'],
      );
    });
  });

  describe('impact paths and SSE verification_feedback helpers', () => {
    test('normalizes forward and reverse impact paths', () => {
      const fwd = normalizeImpactPath({
        source_node: 'tf_module:dev',
        source_type: 'tf_module',
        edge_type: 'provisions',
        weight: 0.9,
        impacted_node: 'k8s_namespace:idp-student-demo',
        impacted_type: 'k8s_namespace',
        direction: 'forward',
      });
      assert.equal(fwd.direction, 'forward');
      assert.equal(fwd.edgeType, 'provisions');
      assert.equal(fwd.weight, 0.9);

      const rev = normalizeImpactPath({
        source_node: 'k8s_namespace:idp-platform',
        edge_type: 'targets_ns',
        impacted_node: 'k8s_workload:idp-backend',
        direction: 'reverse',
      });
      assert.equal(rev.direction, 'reverse');
    });

    test('formats SAT and UNSAT verification_feedback headlines and violations safely', () => {
      assert.equal(
        formatVerificationHeadline({ sat: true, risk_score: 35, risk_tier: 'MEDIUM' }),
        'CEGIS Verification Passed (Risk: 35/100 - MEDIUM)',
      );
      assert.equal(
        formatVerificationHeadline({ sat: false, attempt: 1, max_attempts: 2 }),
        'Verification Counterexample Detected (Repair Attempt 1/2)',
      );
      assert.equal(
        formatVerificationHeadline({}),
        'Verification Counterexample Detected (Repair Attempt 1/2)',
      );

      const v = normalizeViolation({
        rule_id: 'R1_TENANT_REPLICA_QUOTA',
        message: 'Exceeds limit',
        file: 'apps/deploy.yaml',
        node_id: 'k8s_workload:app',
        expected_bound: 3,
        actual_value: 5,
        remediation_hint: 'Reduce replicas to <= 3.',
      });
      assert.equal(v.ruleId, 'R1_TENANT_REPLICA_QUOTA');
      assert.equal(v.expectedBound, 3);
      assert.equal(v.actualValue, 5);
    });
  });
});
