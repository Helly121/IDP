export function parseRiskScore(value) {
  if (value === null || value === undefined || value === '') return null;
  const score = Number(value);
  return Number.isFinite(score) ? score : null;
}

export function classifyRiskTier(value, fallback = null) {
  const normalized = typeof fallback === 'string' ? fallback.toUpperCase() : '';
  if (['LOW', 'MEDIUM', 'HIGH', 'CRITICAL'].includes(normalized)) return normalized;
  const score = parseRiskScore(value);
  if (score === null) return null;
  if (score < 25) return 'LOW';
  if (score < 55) return 'MEDIUM';
  if (score < 80) return 'HIGH';
  return 'CRITICAL';
}

export function sortPendingActions(actions) {
  return [...(Array.isArray(actions) ? actions : [])].sort((a, b) => {
    const aScore = parseRiskScore(a?.risk_score);
    const bScore = parseRiskScore(b?.risk_score);
    if (aScore === null && bScore === null) return createdAtDescending(a, b);
    if (aScore === null) return 1;
    if (bScore === null) return -1;
    if (aScore !== bScore) return bScore - aScore;
    return createdAtDescending(a, b);
  });
}

function createdAtDescending(a, b) {
  const aTime = Date.parse(a?.created_at) || 0;
  const bTime = Date.parse(b?.created_at) || 0;
  return bTime - aTime;
}

export function getCheckedInvariantCount(report) {
  if (!report || typeof report !== 'object') return null;
  for (const key of ['checked_invariants', 'invariant_count', 'checkedInvariantCount']) {
    const value = Number(report[key]);
    if (Number.isInteger(value) && value >= 0) return value;
  }
  if (report.checks && typeof report.checks === 'object' && !Array.isArray(report.checks)) {
    return Object.keys(report.checks).length;
  }
  return null;
}

export function formatRiskTier(tier) {
  const value = String(tier || '').toUpperCase();
  return value ? `${value.charAt(0)}${value.slice(1).toLowerCase()} Risk` : 'Unknown Risk';
}

export function normalizeVerificationFeedback(data) {
  const payload = data && typeof data === 'object' ? data : {};
  const riskScore = parseRiskScore(payload.risk_score);
  const riskTier = typeof payload.risk_tier === 'string'
    ? payload.risk_tier.toUpperCase()
    : 'UNKNOWN';

  const rawViolations = Array.isArray(payload.violations)
    ? payload.violations
    : Array.isArray(payload.counterexamples)
      ? payload.counterexamples
      : [];

  const violations = rawViolations.map((violation) => {
    const details = violation?.details && typeof violation.details === 'object'
      ? violation.details
      : {};
    return {
      ruleId: details.rule_id || violation?.rule_id || 'Unknown rule',
      description: violation?.description || details.description || 'No violation summary provided.',
      files: details.file_paths || violation?.file_paths || [],
      nodes: details.node_ids || violation?.node_ids || [],
      expected: details.expected_bound ?? 'Unavailable',
      actual: details.actual_value ?? 'Unavailable',
      hint: details.repair_hint || 'No repair hint provided.',
    };
  });

  const attempt = Number(payload.attempt);
  const maximum = Number(payload.maximum_attempts);

  return {
    sat: payload.sat === true,
    riskScore,
    riskTier,
    attempt: Number.isFinite(attempt) ? attempt : 1,
    maximum: Number.isFinite(maximum) ? maximum : 2,
    violations,
  };
}
