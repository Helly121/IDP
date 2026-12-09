/**
 * ApprovalsDashboard — Admin/Guide view for managing pending HITL approval requests.
 *
 * Displays a table of pending mutating tool calls with approve/reject actions.
 */

import { Fragment, useState, useEffect, useCallback } from 'react';
import api from '../api/client';
import {
  classifyRiskTier,
  formatRiskTier,
  getCheckedInvariantCount,
  parseRiskScore,
  sortPendingActions,
} from '../utils/verification';
import './ApprovalsDashboard.css';

const STATUS_BADGES = {
  pending: { className: 'badge-warning', label: 'Pending' },
  approved: { className: 'badge-success', label: 'Approved' },
  rejected: { className: 'badge-error', label: 'Rejected' },
};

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
      setActions(tab === 'pending' ? sortPendingActions(data) : data);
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

  return (
    <div className="approvals-page">
      <div className="approvals-header">
        <div>
          <h1 className="approvals-title">Approval Requests</h1>
          <p className="approvals-subtitle">
            Review and manage AI agent actions requiring human approval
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
      ) : actions.length === 0 ? (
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
                <th>Status</th>
                <th>Requested</th>
                <th>Details</th>
                <th>Verification / Risk</th>
                {tab === 'pending' && <th>Actions</th>}
              </tr>
            </thead>
            <tbody>
              {actions.map((action) => {
                const badge = STATUS_BADGES[action.status] || STATUS_BADGES.pending;
                const isExpanded = expandedRow === action.id;

                const report = action.verification_report && typeof action.verification_report === 'object'
                  ? action.verification_report
                  : null;
                const riskScore = parseRiskScore(action.risk_score);
                const riskTier = classifyRiskTier(riskScore, report?.risk_tier);
                const formallyVerified = Boolean(report && report.sat === true);

                return (
                  <Fragment key={action.id}>
                    <tr className={`action-row ${action.status}`}>
                      <td>
                        <code className="tool-name-cell">{action.tool_name}</code>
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
                      <td>
                        <div className="verification-risk-cell">
                          <span className={`verification-status ${formallyVerified ? 'sat' : 'unverified'}`}>
                            {formallyVerified ? 'SAT Verified' : 'Unverified'}
                          </span>
                          {riskScore !== null ? (
                            <span className={`risk-tier risk-${String(riskTier || 'unknown').toLowerCase()}`}>
                              {riskScore.toFixed(1)} — {formatRiskTier(riskTier)}
                            </span>
                          ) : (
                            <span className="risk-tier risk-unknown">No Risk Score</span>
                          )}
                        </div>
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
                      <tr key={`${action.id}-detail`} className="detail-row">
                        <td colSpan={tab === 'pending' ? 6 : 5}>
                          <div className="detail-content">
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
                            {report && (
                              <div className="detail-section verification-details">
                                <h4>Formal Verification</h4>
                                <div className="verification-summary-grid">
                                  <span><strong>Result:</strong> {report.sat === true ? 'SAT' : report.sat === false ? 'UNSAT' : 'Unavailable'}</span>
                                  <span><strong>Risk:</strong> {riskScore !== null ? `${riskScore.toFixed(1)} / 100 — ${riskTier || 'Unknown'}` : 'Unavailable'}</span>
                                  <span><strong>Violations:</strong> {Array.isArray(report.violations) ? report.violations.length : Array.isArray(report.counterexamples) ? report.counterexamples.length : 0}</span>
                                  <span><strong>Checked invariants:</strong> {getCheckedInvariantCount(report) ?? 'Unavailable'}</span>
                                  <span><strong>Verification time:</strong> {Number.isFinite(Number(report.verification_ms)) ? `${Number(report.verification_ms).toFixed(3)} ms` : 'Unavailable'}</span>
                                </div>
                                {report.summary && <p className="verification-summary-text">{report.summary}</p>}

                                <h5>Impacted Resources</h5>
                                {Array.isArray(report.impact_paths) && report.impact_paths.length > 0 ? (
                                  <div className="impact-path-list">
                                    {report.impact_paths.map((path, index) => {
                                      const source = path.source_node || path.source || path.origin_seed || 'Unknown source';
                                      const target = path.impacted_node || path.target || path.impacted || 'Unknown impacted node';
                                      const edge = path.edge_type || path.edge || 'DEPENDENCY';
                                      const direction = String(path.direction || 'forward').toLowerCase();
                                      return (
                                        <div className={`impact-path impact-${direction}`} key={`${source}-${edge}-${target}-${index}`}>
                                          <span className="impact-direction">{direction === 'reverse' ? 'Reverse' : 'Forward'}</span>
                                          <code>{source}</code>
                                          <span aria-label="dependency edge">— {edge} →</span>
                                          <code>{target}</code>
                                        </div>
                                      );
                                    })}
                                  </div>
                                ) : (
                                  <p className="verification-empty">No impacted dependency paths reported.</p>
                                )}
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
