/**
 * Shared helpers for formal verification visualization, blast-radius risk triage,
 * and CEGIS verification_feedback SSE formatting.
 */

export const RISK_TIER_DISPLAY = {
  LOW: { label: 'Low Risk', className: 'risk-low' },
  MEDIUM: { label: 'Medium Risk', className: 'risk-medium' },
  HIGH: { label: 'High Risk', className: 'risk-high' },
  CRITICAL: { label: 'Critical Risk', className: 'risk-critical' },
};

export const DEFAULT_INVARIANT_COUNT = 7;

/**
 * Derive a normalized risk tier ('LOW' | 'MEDIUM' | 'HIGH' | 'CRITICAL' | null)
 * from an explicit tier string or numeric risk_score.
 */
export function resolveRiskTier(action) {
  if (!action) return null;
  const reportTier = action.verification_report?.risk_tier;
  if (typeof reportTier === 'string' && RISK_TIER_DISPLAY[reportTier.toUpperCase()]) {
    return reportTier.toUpperCase();
  }
  const score = action.risk_score;
  if (typeof score !== 'number' || Number.isNaN(score)) {
    return null;
  }
  if (score < 25) return 'LOW';
  if (score < 55) return 'MEDIUM';
  if (score < 80) return 'HIGH';
  return 'CRITICAL';
}

export function getRiskTierMeta(tier) {
  if (!tier) return null;
  return RISK_TIER_DISPLAY[String(tier).toUpperCase()] || null;
}

/**
 * Determine the formal verification certificate status for a PendingAction.
 * Never treats missing metadata as verified.
 */
export function getVerificationStatus(action) {
  const report = action?.verification_report;
  if (!report || typeof report !== 'object' || typeof report.sat !== 'boolean') {
    return { key: 'unverified', label: 'Unverified', className: 'cert-unverified' };
  }
  if (report.sat === true) {
    return { key: 'sat', label: 'SAT Verified', className: 'cert-sat' };
  }
  return { key: 'unsat', label: 'UNSAT', className: 'cert-unsat' };
}

/**
 * Extract checked invariant count from verification metadata without inferring
 * it from violations.length.
 */
export function getCheckedInvariantCount(report) {
  if (!report || typeof report !== 'object') return null;
  if (typeof report.checked_invariants === 'number') return report.checked_invariants;
  if (typeof report.invariants_checked === 'number') return report.invariants_checked;
  if (Array.isArray(report.invariants)) return report.invariants.length;
  if (typeof report.sat === 'boolean') return DEFAULT_INVARIANT_COUNT;
  return null;
}

/**
 * Sort pending actions by risk_score descending, then created_at descending.
 * Legacy records with null/missing risk_score appear after scored records.
 * Returns a new sorted array without mutating the input.
 */
export function sortPendingActionsByRisk(actions) {
  if (!Array.isArray(actions)) return [];
  return [...actions].sort((a, b) => {
    const aHasScore = typeof a?.risk_score === 'number' && !Number.isNaN(a.risk_score);
    const bHasScore = typeof b?.risk_score === 'number' && !Number.isNaN(b.risk_score);

    if (aHasScore && !bHasScore) return -1;
    if (!aHasScore && bHasScore) return 1;
    if (aHasScore && bHasScore && a.risk_score !== b.risk_score) {
      return b.risk_score - a.risk_score;
    }

    const aTime = a?.created_at ? new Date(a.created_at).getTime() : 0;
    const bTime = b?.created_at ? new Date(b.created_at).getTime() : 0;
    return (Number.isNaN(bTime) ? 0 : bTime) - (Number.isNaN(aTime) ? 0 : aTime);
  });
}

/**
 * Normalize an entry from verification_report.impact_paths into a readable trace object.
 */
export function normalizeImpactPath(entry) {
  if (!entry) return null;
  if (typeof entry === 'string') {
    return {
      sourceNode: entry,
      edgeType: 'impacts',
      impactedNode: '',
      direction: 'forward',
      weight: null,
      label: entry,
    };
  }
  if (Array.isArray(entry)) {
    const label = entry.join(' → ');
    return {
      sourceNode: entry[0] || '',
      edgeType: 'depends_on',
      impactedNode: entry[entry.length - 1] || '',
      direction: 'forward',
      weight: null,
      label,
    };
  }
  if (typeof entry === 'object') {
    const sourceNode = entry.source_node || entry.source || '';
    const edgeType = entry.edge_type || 'depends_on';
    const impactedNode = entry.impacted_node || entry.target || '';
    const direction = entry.direction === 'reverse' ? 'reverse' : 'forward';
    const weight = typeof entry.weight === 'number' ? entry.weight : null;
    return {
      sourceNode,
      edgeType,
      impactedNode,
      direction,
      weight,
      label: entry.trace || `${sourceNode} → ${edgeType} → ${impactedNode}`,
    };
  }
  return null;
}

/**
 * Format the primary headline for a verification_feedback SSE event.
 */
export function formatVerificationHeadline(data) {
  const safeData = data && typeof data === 'object' ? data : {};
  if (safeData.sat === true) {
    const score = typeof safeData.risk_score === 'number'
      ? Math.round(safeData.risk_score * 100) / 100
      : 'N/A';
    const tier = safeData.risk_tier ? String(safeData.risk_tier).toUpperCase() : 'UNKNOWN';
    return `CEGIS Verification Passed (Risk: ${score}/100 - ${tier})`;
  }
  const attempt = safeData.attempt ?? 1;
  const maxAttempts = safeData.max_attempts ?? 2;
  return `Verification Counterexample Detected (Repair Attempt ${attempt}/${maxAttempts})`;
}

/**
 * Normalize a Z3 violation object into display-friendly fields.
 */
export function normalizeViolation(v) {
  const obj = v && typeof v === 'object' ? v : {};
  const vals = obj.violating_values && typeof obj.violating_values === 'object'
    ? obj.violating_values
    : {};
  return {
    ruleId: obj.rule_id || obj.property_name || 'POLICY_VIOLATION',
    message: obj.message || 'Formal policy invariant violated.',
    file: obj.file ?? vals.file ?? null,
    nodeId: obj.node_id ?? null,
    expectedBound: obj.expected_bound ?? vals.expected_bound ?? null,
    actualValue: obj.actual_value ?? vals.actual_value ?? null,
    remediationHint: obj.remediation_hint ?? null,
  };
}
