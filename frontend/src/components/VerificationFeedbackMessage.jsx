import { useState } from 'react';
import { normalizeVerificationFeedback } from '../utils/verification';

/**
 * Shared renderer for `verification_feedback` SSE events across AgentPage and AgentPanel.
 */
export default function VerificationFeedbackMessage({ data, icon }) {
  const [expanded, setExpanded] = useState(false);
  const { sat, riskScore, riskTier, attempt, maximum, violations } =
    normalizeVerificationFeedback(data);

  if (sat) {
    return (
      <div className="agent-msg agent-msg-verification passed">
        <span className="agent-msg-icon">{icon}</span>
        <div className="agent-msg-body">
          <span className="agent-msg-label">CEGIS Verification Passed</span>
          <p>
            {riskScore !== null
              ? `CEGIS Verification Passed (Risk: ${riskScore}/100 - ${riskTier})`
              : 'CEGIS Verification Passed'}
          </p>
        </div>
      </div>
    );
  }

  return (
    <div className="agent-msg agent-msg-verification failed">
      <span className="agent-msg-icon">{icon}</span>
      <div className="agent-msg-body">
        <span className="agent-msg-label">Verification Counterexample Detected</span>
        <p>{`Verification Counterexample Detected (Repair Attempt ${attempt}/${maximum})`}</p>
        <p className="cegis-violation-count">
          {violations.length} violation{violations.length === 1 ? '' : 's'} detected
        </p>
        <button className="btn-expand" onClick={() => setExpanded(!expanded)}>
          {expanded ? 'Hide violations ▲' : 'Show violations ▼'}
        </button>
        {expanded && (
          <div className="cegis-violations">
            {violations.length === 0 ? (
              <p className="cegis-empty">No counterexample details were provided.</p>
            ) : (
              violations.map((v, index) => (
                <div className="cegis-violation" key={`${v.ruleId}-${index}`}>
                  <strong>{v.ruleId}</strong>
                  <p>{v.description}</p>
                  <dl>
                    <dt>Conflicting files</dt>
                    <dd>{Array.isArray(v.files) ? (v.files.join(', ') || 'None') : String(v.files)}</dd>
                    <dt>Affected graph nodes</dt>
                    <dd>{Array.isArray(v.nodes) ? (v.nodes.join(', ') || 'None') : String(v.nodes)}</dd>
                    <dt>Expected bound</dt>
                    <dd>{typeof v.expected === 'object' ? JSON.stringify(v.expected) : String(v.expected)}</dd>
                    <dt>Actual value</dt>
                    <dd>{typeof v.actual === 'object' ? JSON.stringify(v.actual) : String(v.actual)}</dd>
                    <dt>Suggested repair</dt>
                    <dd>{v.hint}</dd>
                  </dl>
                </div>
              ))
            )}
          </div>
        )}
      </div>
    </div>
  );
}
