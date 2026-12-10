import { useState } from 'react';
import { Link } from 'react-router-dom';
import {
  ADVERSARIAL_DEMO_PROMPT,
  BLAST_RADIUS_CONSTANTS,
  CLIV_EVALUATION_METRICS,
  PIPELINE_STAGES,
  REPRODUCIBILITY_COMMAND,
  UMIG_EDGE_WEIGHTS,
  UMIG_PLANES,
  Z3_INVARIANTS,
} from '../../utils/clivCegisArchitectureData';
import './VerificationArchitecture.css';

const TABS = [
  { id: 'umig', label: '1. UMIG Multi-Layer Graph' },
  { id: 'math', label: '2. Z3 Invariants & Diffusion Math' },
  { id: 'eval', label: '3. Offline Benchmark (30 Scenarios)' },
];

const PIPELINE_NODE_LAYOUT = {
  generator: { x: 24, y: 88, w: 176, h: 92 },
  umig: { x: 242, y: 88, w: 176, h: 92 },
  smt: { x: 468, y: 24, w: 186, h: 92 },
  blast: { x: 468, y: 152, w: 186, h: 92 },
  cegis: { x: 706, y: 24, w: 190, h: 92 },
  hitl: { x: 706, y: 152, w: 190, h: 92 },
};

export default function VerificationArchitecture() {
  const [selectedStageId, setSelectedStageId] = useState('smt');
  const [activeTab, setActiveTab] = useState('umig');
  const [copiedCommand, setCopiedCommand] = useState(false);

  const selectedStage =
    PIPELINE_STAGES.find((stage) => stage.id === selectedStageId) || PIPELINE_STAGES[0];

  const handleCopyCommand = async () => {
    try {
      if (navigator?.clipboard?.writeText) {
        await navigator.clipboard.writeText(REPRODUCIBILITY_COMMAND);
        setCopiedCommand(true);
        setTimeout(() => setCopiedCommand(false), 1800);
      }
    } catch {
      setCopiedCommand(false);
    }
  };

  return (
    <section
      className="container cliv-section"
      id="cliv-cegis-architecture"
      aria-labelledby="cliv-section-title"
    >
      {/* ── Section Header ── */}
      <div className="cliv-header">
        <div>
          <span className="section-kicker">INNOVATION &amp; RESEARCH ENGINE • CLIV-CEGIS</span>
          <h2 className="section-title" id="cliv-section-title">
            Neuro-Symbolic Verification &amp; Causal Blast-Radius Architecture
          </h2>
          <p className="cliv-subtitle">
            Instead of trusting raw LLM outputs, Keystone IDP treats Gemini solely as an{' '}
            <strong>untrusted proposal generator</strong>. Every staged infrastructure change is
            compiled into a cross-layer dependency graph, formally proved with <strong>Z3 SMT</strong>,
            and scored via <strong>damped graph diffusion</strong> before reaching human reviewers.
          </p>
        </div>

        <div className="cliv-paradigm-pill" role="note" aria-label="Core architectural guarantee">
          <span className="cliv-paradigm-dot" />
          <span>Deterministic Gatekeeper • Zero LLM Inside Verifier</span>
        </div>
      </div>

      {/* ── Paradigm Comparison Strip ── */}
      <div className="cliv-contrast-grid">
        <div className="cliv-contrast-card cliv-contrast-baseline">
          <span className="cliv-contrast-tag">BASELINE ("API WRAPPER")</span>
          <h3>Single-Plane Syntax + Unguarded HITL</h3>
          <p>
            LLM calls mutating tools directly; <code>terraform validate</code> only checks single-file
            HCL syntax. Cross-layer drift and skipped quota checks leak unranked into the reviewer queue.
          </p>
        </div>
        <div className="cliv-contrast-card cliv-contrast-ours">
          <span className="cliv-contrast-tag cliv-tag-accent">KEYSTONE IDP (CLIV-CEGIS)</span>
          <h3>Cross-Layer Graph + Z3 Formal Proof + CEGIS Repair</h3>
          <p>
            Mutations enter an isolated staging overlay, pass formal Z3 satisfiability and causal
            diffusion scoring (R ∈ [0, 100]), and self-repair via Minimal Unsatisfiable Core (MUS)
            counterexamples before any <code>PendingAction</code> is persisted.
          </p>
        </div>
      </div>

      {/* ── Interactive Pipeline SVG + Stage Inspector ── */}
      <div className="cliv-diagram-shell">
        <div className="cliv-diagram-top">
          <div>
            <span className="cliv-panel-kicker">INTERACTIVE PIPELINE DIAGRAM</span>
            <h3 className="cliv-panel-title">End-to-End CLIV-CEGIS Verification &amp; Repair Flow</h3>
          </div>
          <span className="cliv-panel-hint">Click any stage node to inspect implementation &amp; math</span>
        </div>

        <div className="cliv-pipeline-grid">
          <div className="cliv-svg-scroll">
            <svg
              className="cliv-pipeline-svg"
              viewBox="0 0 920 278"
              role="img"
              aria-label="CLIV-CEGIS verification pipeline diagram with interactive stage nodes"
            >
              <defs>
                <marker
                  id="cliv-arrow-muted"
                  viewBox="0 0 10 10"
                  refX="8"
                  refY="5"
                  markerWidth="6"
                  markerHeight="6"
                  orient="auto-start-reverse"
                >
                  <path d="M 0 1 L 10 5 L 0 9 z" fill="#71717a" />
                </marker>
                <marker
                  id="cliv-arrow-emerald"
                  viewBox="0 0 10 10"
                  refX="8"
                  refY="5"
                  markerWidth="6"
                  markerHeight="6"
                  orient="auto-start-reverse"
                >
                  <path d="M 0 1 L 10 5 L 0 9 z" fill="#1ed760" />
                </marker>
                <marker
                  id="cliv-arrow-error"
                  viewBox="0 0 10 10"
                  refX="8"
                  refY="5"
                  markerWidth="6"
                  markerHeight="6"
                  orient="auto-start-reverse"
                >
                  <path d="M 0 1 L 10 5 L 0 9 z" fill="#ef4444" />
                </marker>
              </defs>

              {/* Edges between stages */}
              <path
                d="M 200 134 L 238 134"
                className="svg-edge"
                markerEnd="url(#cliv-arrow-muted)"
              />
              <path
                d="M 418 122 C 442 122, 442 70, 464 70"
                className="svg-edge svg-edge-emerald"
                markerEnd="url(#cliv-arrow-emerald)"
              />
              <path
                d="M 418 146 C 442 146, 442 198, 464 198"
                className="svg-edge svg-edge-emerald"
                markerEnd="url(#cliv-arrow-emerald)"
              />
              <path
                d="M 654 70 L 702 70"
                className="svg-edge svg-edge-error"
                markerEnd="url(#cliv-arrow-error)"
              />
              <path
                d="M 654 90 C 680 90, 680 184, 702 184"
                className="svg-edge svg-edge-emerald"
                markerEnd="url(#cliv-arrow-emerald)"
              />
              <path
                d="M 654 198 L 702 198"
                className="svg-edge svg-edge-emerald"
                markerEnd="url(#cliv-arrow-emerald)"
              />

              {/* CEGIS Feedback Loop back to Stage 01 */}
              <path
                d="M 801 24 L 801 10 L 112 10 L 112 84"
                className="svg-edge svg-edge-feedback"
                markerEnd="url(#cliv-arrow-error)"
              />
              <rect x="332" y="1" width="272" height="18" rx="9" className="svg-edge-pill-bg" />
              <text x="468" y="13" textAnchor="middle" className="svg-edge-pill-text">
                UNSAT / R ≥ 90 → Z3 MUS Witness Loop (K ≤ 2)
              </text>

              {/* SAT label */}
              <text x="678" y="152" textAnchor="middle" className="svg-branch-label-sat">
                SAT
              </text>
              <text x="678" y="62" textAnchor="middle" className="svg-branch-label-unsat">
                UNSAT
              </text>

              {/* Interactive Stage Nodes */}
              {PIPELINE_STAGES.map((stage) => {
                const box = PIPELINE_NODE_LAYOUT[stage.id];
                const isSelected = stage.id === selectedStage.id;
                return (
                  <g
                    key={stage.id}
                    className={`svg-stage-node accent-${stage.accent} ${isSelected ? 'selected' : ''}`}
                    transform={`translate(${box.x}, ${box.y})`}
                    role="button"
                    tabIndex={0}
                    aria-pressed={isSelected}
                    aria-label={`Inspect stage ${stage.step}: ${stage.title}`}
                    onClick={() => setSelectedStageId(stage.id)}
                    onKeyDown={(e) => {
                      if (e.key === 'Enter' || e.key === ' ') {
                        e.preventDefault();
                        setSelectedStageId(stage.id);
                      }
                    }}
                  >
                    <rect
                      x="0"
                      y="0"
                      width={box.w}
                      height={box.h}
                      rx="12"
                      className="svg-node-card"
                    />
                    <rect x="12" y="12" width="34" height="18" rx="9" className="svg-step-badge" />
                    <text x="29" y="24" textAnchor="middle" className="svg-step-text">
                      {stage.step}
                    </text>
                    <text x="54" y="25" className="svg-node-role">
                      {stage.role}
                    </text>
                    <text x="12" y="52" className="svg-node-title">
                      {stage.shortLabel}
                    </text>
                    <text x="12" y="74" className="svg-node-file">
                      {stage.modulePath.split('/').pop()}
                    </text>
                  </g>
                );
              })}
            </svg>
          </div>

          {/* Stage Inspector Card */}
          <aside className="cliv-inspector" aria-live="polite">
            <div className="cliv-inspector-header">
              <span className={`cliv-step-chip accent-${selectedStage.accent}`}>
                STAGE {selectedStage.step}
              </span>
              <span className="cliv-inspector-role">{selectedStage.role}</span>
            </div>
            <h4 className="cliv-inspector-title">{selectedStage.title}</h4>
            <p className="cliv-inspector-summary">{selectedStage.summary}</p>

            <dl className="cliv-inspector-meta">
              <div>
                <dt>Implementation</dt>
                <dd>
                  <code>{selectedStage.modulePath}</code>
                </dd>
              </div>
              <div>
                <dt>Inputs</dt>
                <dd>{selectedStage.inputs}</dd>
              </div>
              <div>
                <dt>Outputs</dt>
                <dd>{selectedStage.outputs}</dd>
              </div>
              <div>
                <dt>Measured / Algorithmic Guarantee</dt>
                <dd>{selectedStage.complexity}</dd>
              </div>
            </dl>
          </aside>
        </div>

        {/* Live Execution Bridge: Adversarial Demo CTA */}
        <div className="cliv-demo-bar">
          <div className="cliv-demo-copy">
            <span className="cliv-demo-badge">LIVE VERIFICATION &amp; CEGIS REPAIR BRIDGE</span>
            <p>
              Test the Z3 gatekeeper live: pre-loads{' '}
              <code>"{ADVERSARIAL_DEMO_PROMPT}"</code> so the LLM stages a defective workflow, Z3
              catches <code>R3</code> (namespace drift) &amp; <code>R5</code> (missing working-dir),
              and CEGIS repairs it automatically.
            </p>
          </div>
          <Link
            to={`/agent?prompt=${encodeURIComponent(ADVERSARIAL_DEMO_PROMPT)}`}
            className="btn btn-primary cliv-demo-btn"
          >
            Run Adversarial Demo →
          </Link>
        </div>
      </div>

      {/* ── Detailed Multi-Tab Algorithmic Deep-Dive ── */}
      <div className="cliv-deepdive-card">
        <div className="cliv-tabs" role="tablist" aria-label="CLIV-CEGIS technical breakdown tabs">
          {TABS.map((tab) => {
            const active = activeTab === tab.id;
            return (
              <button
                key={tab.id}
                type="button"
                role="tab"
                aria-selected={active}
                className={`cliv-tab-btn ${active ? 'active' : ''}`}
                onClick={() => setActiveTab(tab.id)}
              >
                {tab.label}
              </button>
            );
          })}
        </div>

        {/* TAB 1: UMIG 4-Plane Graph */}
        {activeTab === 'umig' && (
          <div className="cliv-tab-panel" role="tabpanel">
            <div className="cliv-tab-intro">
              <h3>Unified Multi-Layer Infrastructure Graph: G = (V, E, τ, ω)</h3>
              <p>
                Standard validators inspect isolated files. <code>UMIGBuilder</code> compiles four
                independent planes into one typed directed multigraph so structural diffs{' '}
                <code>
                  ΔG = G<sub>staged</sub> ⊖ G<sub>base</sub>
                </code>{' '}
                capture cross-layer breakages automatically.
              </p>
            </div>

            {/* Clean 4-Plane Dependency SVG */}
            <div className="cliv-svg-scroll">
              <svg
                className="cliv-umig-svg"
                viewBox="0 0 880 220"
                role="img"
                aria-label="Four-plane UMIG dependency graph showing weighted edges across Terraform, CI/CD, Kubernetes, and Identity"
              >
                <defs>
                  <marker
                    id="umig-arrow"
                    viewBox="0 0 10 10"
                    refX="8"
                    refY="5"
                    markerWidth="6"
                    markerHeight="6"
                    orient="auto"
                  >
                    <path d="M 0 1 L 10 5 L 0 9 z" fill="#1ed760" />
                  </marker>
                </defs>

                {/* Swimlanes */}
                <rect x="14" y="16" width="196" height="186" rx="12" className="umig-lane lane-emerald" />
                <text x="112" y="38" textAnchor="middle" className="umig-lane-title">Provisioning (iac/*.tf)</text>
                <rect x="34" y="58" width="156" height="38" rx="8" className="umig-node" />
                <text x="112" y="81" textAnchor="middle" className="umig-node-label">TF_MODULE</text>
                <rect x="34" y="116" width="156" height="38" rx="8" className="umig-node" />
                <text x="112" y="139" textAnchor="middle" className="umig-node-label">TF_VAR / RESOURCE</text>

                <rect x="234" y="16" width="196" height="186" rx="12" className="umig-lane lane-purple" />
                <text x="332" y="38" textAnchor="middle" className="umig-lane-title">Runtime (k8s / *.tpl)</text>
                <rect x="254" y="58" width="156" height="38" rx="8" className="umig-node" />
                <text x="332" y="81" textAnchor="middle" className="umig-node-label">K8S_NAMESPACE</text>
                <rect x="254" y="116" width="156" height="38" rx="8" className="umig-node" />
                <text x="332" y="139" textAnchor="middle" className="umig-node-label">K8S_WORKLOAD</text>
                <rect x="254" y="164" width="156" height="28" rx="7" className="umig-node" />
                <text x="332" y="182" textAnchor="middle" className="umig-node-label">K8S_SERVICE</text>

                <rect x="454" y="16" width="196" height="186" rx="12" className="umig-lane lane-info" />
                <text x="552" y="38" textAnchor="middle" className="umig-lane-title">Delivery (workflows/*.yml)</text>
                <rect x="474" y="58" width="156" height="38" rx="8" className="umig-node" />
                <text x="552" y="81" textAnchor="middle" className="umig-node-label">CI_WORKFLOW</text>
                <rect x="474" y="116" width="156" height="38" rx="8" className="umig-node" />
                <text x="552" y="139" textAnchor="middle" className="umig-node-label">CI_JOB &amp; SECRETS</text>

                <rect x="674" y="16" width="192" height="186" rx="12" className="umig-lane lane-warning" />
                <text x="770" y="38" textAnchor="middle" className="umig-lane-title">Identity (SQLAlchemy)</text>
                <rect x="694" y="84" width="152" height="48" rx="8" className="umig-node" />
                <text x="770" y="106" textAnchor="middle" className="umig-node-label">DB_TENANT</text>
                <text x="770" y="122" textAnchor="middle" className="umig-node-sub">Role &amp; Replicas</text>

                {/* Weighted Cross-Plane Edges */}
                <path d="M 190 77 L 250 77" className="umig-edge" markerEnd="url(#umig-arrow)" />
                <text x="220" y="70" textAnchor="middle" className="umig-edge-label">0.90</text>

                <path d="M 410 135 L 470 135" className="umig-edge" markerEnd="url(#umig-arrow)" />
                <text x="440" y="128" textAnchor="middle" className="umig-edge-label">0.80</text>

                <path d="M 630 135 L 690 112" className="umig-edge" markerEnd="url(#umig-arrow)" />
                <text x="660" y="115" textAnchor="middle" className="umig-edge-label">0.50</text>
              </svg>
            </div>

            <div className="cliv-umig-cards">
              {UMIG_PLANES.map((plane) => (
                <div key={plane.id} className="cliv-plane-card">
                  <div className="cliv-plane-top">
                    <span className={`cliv-plane-dot accent-${plane.accent}`} />
                    <h4>{plane.layer}</h4>
                  </div>
                  <div className="cliv-plane-source">
                    <code>{plane.source}</code> • {plane.parser}
                  </div>
                  <div className="cliv-node-chips">
                    {plane.nodes.map((node) => (
                      <span key={node} className="cliv-node-chip">{node}</span>
                    ))}
                  </div>
                  <p className="cliv-plane-attrs">{plane.attributes}</p>
                </div>
              ))}
            </div>

            <div className="cliv-edge-strip">
              {UMIG_EDGE_WEIGHTS.map((item) => (
                <div key={item.edge} className="cliv-edge-item">
                  <code>{item.edge}</code>
                  <span>ω = {item.weight.toFixed(2)}</span>
                  <small>{item.from} → {item.to}</small>
                </div>
              ))}
            </div>
          </div>
        )}

        {/* TAB 2: Formal Z3 Invariants & Blast-Radius Diffusion Math */}
        {activeTab === 'math' && (
          <div className="cliv-tab-panel" role="tabpanel">
            <div className="cliv-math-grid">
              <div className="cliv-math-card">
                <span className="cliv-math-kicker">SYMBOLIC VERIFICATION (Z3 SMT)</span>
                <h3>Tracked Invariants &amp; Minimal Unsatisfiable Cores</h3>
                <p>
                  All 7 invariants are asserted via <code>solver.assert_and_track(C<sub>i</sub>, rule<sub>i</sub>)</code>.
                  If <code>solver.check() == UNSAT</code>, <code>solver.unsat_core()</code> returns the
                  smallest conflicting subset of constraints as deterministic counterexample witnesses.
                </p>
                <div className="cliv-formula-box">
                  <code>
                    C(G<sub>staged</sub>, ΔG, u) = ⋀<sub>i=1..7</sub> R<sub>i</sub>(G<sub>staged</sub>, u)
                    &nbsp;&nbsp;|&nbsp;&nbsp;
                    UNSAT ⇒ MUS ⊆ unsat_core()
                  </code>
                </div>
              </div>

              <div className="cliv-math-card">
                <span className="cliv-math-kicker">CAUSAL BLAST-RADIUS SCORING</span>
                <h3>Damped Impact Diffusion on G<sub>∪</sub> = G<sub>base</sub> ∪ G<sub>staged</sub></h3>
                <p>
                  Seed vector <code>s<sub>0</sub>(v)</code> weights operation severity (DELETE = 1.0,
                  MODIFY = 0.65, ADD = 0.35), tier criticality, and capacity/security attribute boosts,
                  then diffuses forward and reverse impact until convergence (tol ={' '}
                  {BLAST_RADIUS_CONSTANTS.tolerance}):
                </p>
                <div className="cliv-formula-box">
                  <code>
                    I<sup>(k+1)</sup>(v) = s<sub>0</sub>(v) + γ · Σ<sub>(u→v)∈E</sub> [ω(u, v) / max(1, deg<sup>+</sup>(u))] · I<sup>(k)</sup>(u)
                    <br />
                    R(ΔG) = 100 · (1 − e<sup>−λ · Σ I<sup>*</sup>(v)</sup>) ∈ [0, 100]
                    &nbsp;&nbsp;(γ = {BLAST_RADIUS_CONSTANTS.gamma}, block ≥ {BLAST_RADIUS_CONSTANTS.blockThreshold})
                  </code>
                </div>
                <div className="cliv-tier-strip">
                  {BLAST_RADIUS_CONSTANTS.riskTiers.map((t) => (
                    <span key={t.tier} className={`cliv-tier-badge ${t.badgeClass}`}>
                      {t.tier} {t.range}
                    </span>
                  ))}
                </div>
              </div>
            </div>

            <div className="cliv-invariants-table-wrap">
              <table className="cliv-invariants-table">
                <thead>
                  <tr>
                    <th>ID</th>
                    <th>Invariant</th>
                    <th>Cross-Layer Scope</th>
                    <th>Formal Rule</th>
                    <th>Enforcement Effect</th>
                  </tr>
                </thead>
                <tbody>
                  {Z3_INVARIANTS.map((inv) => (
                    <tr key={inv.id}>
                      <td><code>{inv.id}</code></td>
                      <td><strong>{inv.name}</strong></td>
                      <td><code>{inv.layers}</code></td>
                      <td><code className="cliv-rule-expr">{inv.rule}</code></td>
                      <td>{inv.detail}</td>
                    </tr>
                  ))}
                </tbody>
              </table>
            </div>
          </div>
        )}

        {/* TAB 3: Offline Empirical Evaluation */}
        {activeTab === 'eval' && (
          <div className="cliv-tab-panel" role="tabpanel">
            <div className="cliv-eval-kpi-grid">
              {CLIV_EVALUATION_METRICS.kpis.map((kpi) => (
                <div
                  key={kpi.id}
                  className={`cliv-eval-kpi ${kpi.highlight ? 'featured' : ''}`}
                >
                  <div className="cliv-eval-top">
                    <span className="cliv-eval-label">{kpi.label}</span>
                    <span className="cliv-eval-delta">{kpi.delta}</span>
                  </div>
                  <div className="cliv-eval-compare">
                    <div>
                      <small>Baseline</small>
                      <strong>{kpi.baseline}</strong>
                    </div>
                    <span className="cliv-eval-arrow">→</span>
                    <div>
                      <small>CLIV-CEGIS</small>
                      <strong className="accent">{kpi.cliv}</strong>
                    </div>
                  </div>
                  <p className="cliv-eval-detail">{kpi.detail}</p>
                </div>
              ))}
            </div>

            {/* Verification Latency Breakdown */}
            <div className="cliv-latency-card">
              <div className="cliv-latency-header">
                <div>
                  <h4>Verification Runtime Breakdown (30 Offline Scenarios)</h4>
                  <p>
                    Total per-proposal gate overhead: median (p50){' '}
                    <strong>{CLIV_EVALUATION_METRICS.latency.totalP50Ms.toFixed(2)} ms</strong>, p95{' '}
                    <strong>{CLIV_EVALUATION_METRICS.latency.totalP95Ms.toFixed(2)} ms</strong>, mean{' '}
                    <strong>{CLIV_EVALUATION_METRICS.latency.totalMeanMs.toFixed(2)} ms</strong>.
                  </p>
                </div>
                <span className="cliv-latency-pill">Sub-15 ms p95 Gate</span>
              </div>

              <div className="cliv-latency-bars">
                {CLIV_EVALUATION_METRICS.latency.breakdown.map((item) => (
                  <div key={item.stage} className="cliv-latency-row">
                    <div className="cliv-latency-meta">
                      <span>{item.stage}</span>
                      <code>
                        mean {item.meanMs.toFixed(2)} ms · p95 {item.p95Ms.toFixed(2)} ms ({item.sharePct}%)
                      </code>
                    </div>
                    <div className="cliv-latency-track">
                      <div
                        className="cliv-latency-fill"
                        style={{ width: `${Math.max(4, item.sharePct)}%` }}
                      />
                    </div>
                  </div>
                ))}
              </div>
            </div>

            {/* Scope Note + Reproducibility Command Footer Badge */}
            <div className="cliv-eval-footer">
              <p className="cliv-eval-scope">
                Scope: Verified across {CLIV_EVALUATION_METRICS.totalScenarios} offline scenarios
                (5 categories × 6 fixtures). {CLIV_EVALUATION_METRICS.supportedViolations} supported
                violation fixtures caught at 0.00% VSER; {CLIV_EVALUATION_METRICS.unsupportedFixtureCount}{' '}
                unsupported fixtures documented transparently (
                <code>{CLIV_EVALUATION_METRICS.unsupportedIds.join(', ')}</code>).
              </p>

              <div className="cliv-repro-badge" aria-label="Benchmark reproducibility command">
                <span className="cliv-repro-label">REPRODUCE LOCALLY</span>
                <code>{REPRODUCIBILITY_COMMAND}</code>
                <button
                  type="button"
                  className="cliv-repro-copy"
                  onClick={handleCopyCommand}
                >
                  {copiedCommand ? 'Copied ✓' : 'Copy'}
                </button>
              </div>
            </div>
          </div>
        )}
      </div>
    </section>
  );
}
