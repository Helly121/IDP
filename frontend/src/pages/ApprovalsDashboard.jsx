/**
 * ApprovalsDashboard — Admin/Guide view for managing pending HITL approval requests.
 *
 * Displays blast-radius risk triage badges, formal SAT verification certificates,
 * priority sorting (risk_score desc, created_at desc), and expanded dependency traces.
 */

import { Fragment, useState, useEffect, useCallback, useMemo } from 'react';
import api from '../api/client';
import {
  getCheckedInvariantCount,
  getRiskTierMeta,
  getVerificationStatus,
  normalizeImpactPath,
  normalizeViolation,
  resolveRiskTier,
  sortPendingActionsByRisk,
} from '../utils/verificationHelpers';
import './ApprovalsDashboard.css';

const STATUS_BADGES = {
  pending: { className: 'badge-warning', label: 'Pending' },
  approved: { className: 'badge-success', label: 'Approved' },
  rejected: { className: 'badge-error', label: 'Rejected' },
};

function formatValue(val) {
  if (val === null || val === undefined) return '—';
  if (typeof val === 'object') return JSON.stringify(val);
  return String(val);
}

export default function ApprovalsDashboard() {
  const [actions, setActions] = useState([]);
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState(null);
  const [processing, setProcessing] = useState(null);
  const [tab, setTab] = useState('pending');
  const [expandedRow, setExpandedRow] = useState(null);

  const fetchActions = useCallback(async () => {
    try {
      setError(null);
      const data = tab === 'pending'
        ? await api.listPendingApprovals()
        : await api.listAllApprovals();
      setActions(Array.isArray(data) ? data : []);
    } catch (err) {
      setError(err.message);
    } finally {
      setLoading(false);
    }
  }, [tab]);

  useEffect(() => {
    fetchActions();
    const interval = setInterval(fetchActions, 10000);
    return () => clearInterval(interval);
  }, [fetchActions]);

  const sortedActions = useMemo(
    () => (tab === 'pending' ? sortPendingActionsByRisk(actions) : actions),
    [actions, tab],
  );

  const handleApprove = async (actionId) => {
    setProcessing(actionId);
    try {
      await api.approveAction(actionId);
      await fetchActions();
    } catch (err) {
      setError(err.message);
    } finally {
      setProcessing(null);
    }
  };

  const handleReject = async (actionId) => {
    const reason = prompt('Reason for rejection (optional):');
    setProcessing(actionId);
    try {
      await api.rejectAction(actionId, reason || undefined);
      await fetchActions();
    } catch (err) {
      setError(err.message);
    } finally {
      setProcessing(null);
    }
  };

  const colCount = tab === 'pending' ? 7 : 6;

  return (
    <div className="approvals-page">
      <div className="approvals-header">
        <div>
          <h1 className="approvals-title">Approval Requests</h1>
          <p className="approvals-subtitle">
            Review and manage AI agent actions prioritized by blast-radius risk and formal verification
          </p>
        </div>
        <button className="btn btn-secondary" onClick={fetchActions}>
          ↻ Refresh
        </button>
      </div>

      {/* Tabs */}
      <div className="approvals-tabs">
        <button
          className={`tab-btn ${tab === 'pending' ? 'active' : ''}`}
          onClick={() => setTab('pending')}
        >
          ⏳ Pending
        </button>
        <button
          className={`tab-btn ${tab === 'all' ? 'active' : ''}`}
          onClick={() => setTab('all')}
        >
          📋 All Actions
        </button>
      </div>

      {error && (
        <div className="approvals-error">
          <span>❌</span> {error}
        </div>
      )}

      {loading ? (
        <div className="approvals-loading">
          <div className="spinner" />
          <p>Loading approval requests...</p>
        </div>
      ) : sortedActions.length === 0 ? (
        <div className="approvals-empty">
          <div className="empty-icon">✅</div>
          <h3>No {tab === 'pending' ? 'pending' : ''} approval requests</h3>
          <p>
            {tab === 'pending'
              ? 'All mutating AI actions have been reviewed.'
              : 'No actions have been recorded yet.'}
          </p>
        </div>
      ) : (
        <div className="approvals-table-wrapper">
          <table className="approvals-table">
            <thead>
              <tr>
                <th>Tool</th>
                <th>Risk</th>
                <th>Verification</th>
                <th>Status</th>
                <th>Requested</th>
                <th>Details</th>
                {tab === 'pending' && <th>Actions</th>}
              </tr>
            </thead>
            <tbody>
              {sortedActions.map((action) => {
                const badge = STATUS_BADGES[action.status] || STATUS_BADGES.pending;
                const isExpanded = expandedRow === action.id;
                const tier = resolveRiskTier(action);
                const tierMeta = getRiskTierMeta(tier);
                const certStatus = getVerificationStatus(action);
                const report = action.verification_report;
                const hasScore = typeof action.risk_score === 'number' && !Number.isNaN(action.risk_score);
                const impactPaths = Array.isArray(report?.impact_paths)
                  ? report.impact_paths.map(normalizeImpactPath).filter(Boolean)
                  : [];
                const violations = Array.isArray(report?.violations)
                  ? report.violations.map(normalizeViolation)
                  : [];
                const invariantCount = getCheckedInvariantCount(report);

                return (
                  <Fragment key={action.id}>
                    <tr className={`action-row ${action.status}`}>
                      <td>
                        <code className="tool-name-cell">{action.tool_name}</code>
                      </td>
                      <td>
                        {tierMeta ? (
                          <span className={`risk-badge ${tierMeta.className}`}>
                            {tierMeta.label}
                            {hasScore && (
                              <span className="risk-score-num">
                                {Math.round(action.risk_score * 100) / 100}/100
                              </span>
                            )}
                          </span>
                        ) : (
                          <span className="risk-badge risk-none">No Risk Data</span>
                        )}
                      </td>
                      <td>
                        <span className={`cert-badge ${certStatus.className}`}>
                          {certStatus.label}
                        </span>
                      </td>
                      <td>
                        <span className={`badge ${badge.className}`}>
                          <span className="badge-dot" />
                          {badge.label}
                        </span>
                      </td>
                      <td className="td-time">
                        {new Date(action.created_at).toLocaleString()}
                      </td>
                      <td>
                        <button
                          className="btn-expand-row"
                          onClick={() => setExpandedRow(isExpanded ? null : action.id)}
                        >
                          {isExpanded ? 'Hide ▲' : 'View ▼'}
                        </button>
                      </td>
                      {tab === 'pending' && (
                        <td className="td-actions">
                          <button
                            className="btn btn-approve"
                            onClick={() => handleApprove(action.id)}
                            disabled={processing === action.id}
                          >
                            {processing === action.id ? '...' : '✓ Approve'}
                          </button>
                          <button
                            className="btn btn-reject"
                            onClick={() => handleReject(action.id)}
                            disabled={processing === action.id}
                          >
                            ✕ Reject
                          </button>
                        </td>
                      )}
                    </tr>
                    {isExpanded && (
                      <tr className="detail-row">
                        <td colSpan={colCount}>
                          <div className="detail-content">
                            {/* Verification & Blast-Radius Details */}
                            <div className="detail-section verification-detail-panel">
                              <h4>Formal Verification &amp; Blast-Radius Analysis</h4>
                              {report ? (
                                <>
                                  <div className="verification-metrics-grid">
                                    <div className="metric-card">
                                      <span className="metric-label">Result</span>
                                      <strong className={`metric-value ${certStatus.className}`}>
                                        {certStatus.label}
                                      </strong>
                                    </div>
                                    <div className="metric-card">
                                      <span className="metric-label">Risk Score</span>
                                      <strong className="metric-value">
                                        {hasScore ? `${action.risk_score}/100` : 'N/A'}
                                        {tierMeta ? ` (${tierMeta.label})` : ''}
                                      </strong>
                                    </div>
                                    <div className="metric-card">
                                      <span className="metric-label">Checked Invariants</span>
                                      <strong className="metric-value">
                                        {invariantCount !== null ? invariantCount : '—'}
                                      </strong>
                                    </div>
                                    <div className="metric-card">
                                      <span className="metric-label">Violations</span>
                                      <strong className="metric-value">{violations.length}</strong>
                                    </div>
                                    <div className="metric-card">
                                      <span className="metric-label">Verification Time</span>
                                      <strong className="metric-value">
                                        {typeof report.verification_ms === 'number'
                                          ? `${report.verification_ms} ms`
                                          : 'N/A'}
                                      </strong>
                                    </div>
                                  </div>

                                  {report.summary && (
                                    <p className="verification-summary-text">{report.summary}</p>
                                  )}

                                  <div className="impact-paths-section">
                                    <h5>Impacted Resources &amp; Dependency Traces</h5>
                                    {impactPaths.length === 0 ? (
                                      <p className="muted-empty-text">
                                        No downstream dependency impact paths recorded.
                                      </p>
                                    ) : (
                                      <ul className="impact-paths-list">
                                        {impactPaths.map((trace, idx) => (
                                          <li key={idx} className="impact-path-item">
                                            <span className={`prop-badge prop-${trace.direction}`}>
                                              {trace.direction === 'reverse' ? '← Reverse' : '→ Forward'}
                                            </span>
                                            <code className="trace-node">{trace.sourceNode}</code>
                                            {trace.impactedNode && (
                                              <>
                                                <span className="trace-edge">
                                                  —[{trace.edgeType}
                                                  {trace.weight !== null ? ` · ω=${trace.weight}` : ''}]→
                                                </span>
                                                <code className="trace-node">{trace.impactedNode}</code>
                                              </>
                                            )}
                                          </li>
                                        ))}
                                      </ul>
                                    )}
                                  </div>

                                  {violations.length > 0 && (
                                    <div className="detail-violations-section">
                                      <h5>Z3 Counterexample Violations</h5>
                                      <ul className="detail-violations-list">
                                        {violations.map((v, idx) => (
                                          <li key={idx} className="detail-violation-card">
                                            <div className="violation-header">
                                              <code>{v.ruleId}</code>
                                              {v.file && <span className="violation-file">{v.file}</span>}
                                            </div>
                                            <p>{v.message}</p>
                                            <div className="violation-kv">
                                              {v.nodeId && <span>Node: <code>{v.nodeId}</code></span>}
                                              {v.expectedBound !== null && (
                                                <span>Expected: <code>{formatValue(v.expectedBound)}</code></span>
                                              )}
                                              {v.actualValue !== null && (
                                                <span>Actual: <code>{formatValue(v.actualValue)}</code></span>
                                              )}
                                            </div>
                                            {v.remediationHint && (
                                              <p className="violation-hint">Hint: {v.remediationHint}</p>
                                            )}
                                          </li>
                                        ))}
                                      </ul>
                                    </div>
                                  )}
                                </>
                              ) : (
                                <p className="muted-empty-text">
                                  Unverified legacy action — no formal verification report recorded.
                                </p>
                              )}
                            </div>

                            <div className="detail-section">
                              <h4>Parameters</h4>
                              <pre>{JSON.stringify(action.tool_params, null, 2)}</pre>
                            </div>
                            {action.result && (
                              <div className="detail-section">
                                <h4>Result</h4>
                                <pre>{JSON.stringify(action.result, null, 2)}</pre>
                              </div>
                            )}
                            <div className="detail-meta">
                              <span>Action ID: {action.id}</span>
                              {action.reviewed_by && (
                                <span>Reviewed by: {action.reviewed_by}</span>
                              )}
                            </div>
                          </div>
                        </td>
                      </tr>
                    )}
                  </Fragment>
                );
              })}
            </tbody>
          </table>
        </div>
      )}
    </div>
  );
}
