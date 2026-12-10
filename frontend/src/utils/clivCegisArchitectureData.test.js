import test from 'node:test';
import assert from 'node:assert/strict';

import {
  ADVERSARIAL_DEMO_PROMPT,
  BLAST_RADIUS_CONSTANTS,
  CLIV_EVALUATION_METRICS,
  PIPELINE_STAGES,
  REPRODUCIBILITY_COMMAND,
  UMIG_EDGE_WEIGHTS,
  UMIG_PLANES,
  Z3_INVARIANTS,
} from './clivCegisArchitectureData.js';

test('pipeline stages cover generator, UMIG, Z3, blast radius, CEGIS, and HITL', () => {
  assert.deepEqual(
    PIPELINE_STAGES.map((stage) => stage.id),
    ['generator', 'umig', 'smt', 'blast', 'cegis', 'hitl'],
  );
  for (const stage of PIPELINE_STAGES) {
    assert.ok(stage.modulePath.includes('backend/app/'));
    assert.ok(stage.summary.length > 20);
  }
});

test('UMIG planes and edge weights match 4-plane weighted multigraph model', () => {
  assert.equal(UMIG_PLANES.length, 4);
  assert.equal(UMIG_EDGE_WEIGHTS.length, 6);
  for (const edge of UMIG_EDGE_WEIGHTS) {
    assert.ok(edge.weight > 0 && edge.weight <= 1);
  }
});

test('Z3 invariant catalog covers R1 through R7', () => {
  assert.deepEqual(
    Z3_INVARIANTS.map((inv) => inv.id),
    ['R1', 'R2', 'R3', 'R4', 'R5', 'R6', 'R7'],
  );
});

test('offline evaluation constants preserve verified latency shares and benchmark bounds', () => {
  assert.equal(CLIV_EVALUATION_METRICS.totalScenarios, 30);
  assert.equal(BLAST_RADIUS_CONSTANTS.gamma, 0.65);
  assert.equal(REPRODUCIBILITY_COMMAND, 'python backend/scripts/verify_bench.py --fake');
  assert.ok(ADVERSARIAL_DEMO_PROMPT.includes('ghost-namespace'));
  assert.ok(ADVERSARIAL_DEMO_PROMPT.includes('iac/missing-dir'));
  assert.ok(!/\b(push|github|repo)\b/i.test(ADVERSARIAL_DEMO_PROMPT));
  const shareSum = CLIV_EVALUATION_METRICS.latency.breakdown.reduce(
    (sum, item) => sum + item.sharePct,
    0,
  );
  assert.ok(Math.abs(shareSum - 100) < 0.2);
});
