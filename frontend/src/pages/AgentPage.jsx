/**
 * AgentPage - Live AI DevOps mentor full-page chat interface.
 * Retains unique per-service chat threads via GET/DELETE /api/v1/agent/history
 * and streams real-time reasoning via POST /api/v1/agent/run.
 */

import { useState, useRef, useEffect, useMemo, useCallback } from 'react';
import { useNavigate, useSearchParams } from 'react-router-dom';
import api from '../api/client';
import VerificationFeedbackMessage from '../components/VerificationFeedbackMessage';
import './AgentPage.css';

// Clean SVG Icons for event types
const EventIcons = {
  thinking: (
    <svg width="18" height="18" viewBox="0 0 24 24" fill="none" stroke="#6ee7b7" strokeWidth="2" strokeLinecap="round" strokeLinejoin="round" style={{ animation: 'pulse-dot 1.4s infinite' }}>
      <circle cx="12" cy="12" r="9" />
      <path d="M12 7v5l3 3" />
    </svg>
  ),
  tool_call: (
    <svg width="18" height="18" viewBox="0 0 24 24" fill="none" stroke="#60a5fa" strokeWidth="2" strokeLinecap="round" strokeLinejoin="round">
      <polyline points="4 17 10 11 4 5" />
      <line x1="12" y1="19" x2="20" y2="19" />
    </svg>
  ),
  tool_result: (
    <svg width="18" height="18" viewBox="0 0 24 24" fill="none" stroke="#6ee7b7" strokeWidth="2" strokeLinecap="round" strokeLinejoin="round">
      <path d="M22 11.08V12a10 10 0 1 1-5.93-9.14" />
      <polyline points="22 4 12 14.01 9 11.01" />
    </svg>
  ),
  approval_required: (
    <svg width="18" height="18" viewBox="0 0 24 24" fill="none" stroke="#fb923c" strokeWidth="2" strokeLinecap="round" strokeLinejoin="round">
      <path d="M10.29 3.86L1.82 18a2 2 0 0 0 1.71 3h16.94a2 2 0 0 0 1.71-3L13.71 3.86a2 2 0 0 0-3.42 0z" />
      <line x1="12" y1="9" x2="12" y2="13" />
      <line x1="12" y1="17" x2="12.01" y2="17" />
    </svg>
  ),
  verification_feedback: (
    <svg width="18" height="18" viewBox="0 0 24 24" fill="none" stroke="#1ed760" strokeWidth="2" strokeLinecap="round" strokeLinejoin="round">
      <path d="M12 22s8-4 8-10V5l-8-3-8 3v7c0 6 8 10 8 10z" />
    </svg>
  ),
  final_response: (
    <svg width="20" height="20" viewBox="0 0 32 32" fill="none" xmlns="http://www.w3.org/2000/svg">
      <circle cx="16" cy="16" r="14" stroke="#6ee7b7" strokeWidth="2.5" />
      <path d="M16 4C9.37258 4 4 9.37258 4 16C4 22.6274 9.37258 28 16 28C22.6274 28 28 22.6274 28 16C28 12.5 26.5 9 24 6.5C21.5 4 18.5 4 16 4Z" fill="#6ee7b7" />
      <circle cx="18.5" cy="14.5" r="9.5" fill="#0b0f19" />
    </svg>
  ),
  error: (
    <svg width="18" height="18" viewBox="0 0 24 24" fill="none" stroke="#ef4444" strokeWidth="2" strokeLinecap="round" strokeLinejoin="round">
      <circle cx="12" cy="12" r="10" />
      <line x1="15" y1="9" x2="9" y2="15" />
      <line x1="9" y1="9" x2="15" y2="15" />
    </svg>
  ),
  user: (
    <svg width="18" height="18" viewBox="0 0 24 24" fill="none" stroke="#6ee7b7" strokeWidth="2" strokeLinecap="round" strokeLinejoin="round">
      <path d="M20 21v-2a4 4 0 0 0-4-4H8a4 4 0 0 0-4 4v2" />
      <circle cx="12" cy="7" r="4" />
    </svg>
  ),
};

function AgentMessage({ event, actionStatus }) {
  const { type, data } = event;
  const [expanded, setExpanded] = useState(false);

  if (type === 'thinking') {
    return (
      <div className="agent-msg agent-msg-thinking">
        <span className="agent-msg-icon">{EventIcons.thinking}</span>
        <div className="agent-msg-body">
          <span className="agent-msg-label">Thinking</span>
          <p>{data?.message || 'Analyzing your request and determining the best approach...'}</p>
          <div className="thinking-dots"><span /><span /><span /></div>
        </div>
      </div>
    );
  }

  if (type === 'tool_call') {
    return (
      <div className={`agent-msg agent-msg-tool-call ${data?.is_mutating ? 'mutating' : ''}`}>
        <span className="agent-msg-icon">{EventIcons.tool_call}</span>
        <div className="agent-msg-body">
          <span className="agent-msg-label">
            Tool Call {data?.is_mutating && <span className="badge-mutating">MUTATING</span>}
          </span>
          <code className="tool-name">{data?.tool_name}</code>
          {data?.params && Object.keys(data.params).length > 0 && (
            <>
              <button className="btn-expand" onClick={() => setExpanded(!expanded)}>
                {expanded ? 'Hide params' : 'Show params'}
              </button>
              {expanded && (
                <pre className="tool-params">{JSON.stringify(data.params, null, 2)}</pre>
              )}
            </>
          )}
        </div>
      </div>
    );
  }

  if (type === 'tool_result') {
    return (
      <div className={`agent-msg agent-msg-tool-result ${data?.success ? 'success' : 'failure'}`}>
        <span className="agent-msg-icon">{EventIcons.tool_result}</span>
        <div className="agent-msg-body">
          <span className="agent-msg-label">
            {data?.tool_name} - {data?.success ? 'Success' : 'Failed'}
          </span>
          {data?.result && (
            <>
              <button className="btn-expand" onClick={() => setExpanded(!expanded)}>
                {expanded ? 'Hide result' : 'Show result'}
              </button>
              {expanded && (
                <pre className="tool-params">{JSON.stringify(data.result, null, 2)}</pre>
              )}
            </>
          )}
        </div>
      </div>
    );
  }

  if (type === 'verification_feedback') {
    return (
      <VerificationFeedbackMessage
        data={data}
        icon={EventIcons.verification_feedback}
      />
    );
  }

  if (type === 'approval_required') {
    const status = actionStatus?.status || 'pending';
    const resultObj = actionStatus?.result;
    const isFailed = status === 'approved' && resultObj?.success === false;
    const stateClass =
      status === 'rejected'
        ? 'rejected'
        : isFailed
          ? 'failed'
          : status === 'approved'
            ? 'approved'
            : 'pending';
    const statusLabel =
      status === 'rejected'
        ? 'Approval Rejected'
        : isFailed
          ? 'Approved — Execution Failed'
          : status === 'approved'
            ? 'Approved & Executed'
            : 'Approval Required';

    return (
      <div className={`agent-msg agent-msg-approval ${stateClass}`}>
        <span className="agent-msg-icon">{EventIcons.approval_required}</span>
        <div className="agent-msg-body">
          <span className="agent-msg-label">{statusLabel}</span>
          <p>{data?.message}</p>
          <div className="approval-details">
            <code>{data?.tool_name}</code>
            <span className="approval-id">ID: {data?.action_id?.slice(0, 8)}...</span>
          </div>
          {status === 'pending' && (
            <p className="approval-hint">
              Waiting for a guide or admin in the Approvals Dashboard. This workflow will continue automatically once approved.
            </p>
          )}
          {status === 'rejected' && (
            <p className="approval-outcome rejected-text">
              {actionStatus?.rejection_reason
                ? `Reason: ${actionStatus.rejection_reason}`
                : 'Rejected by reviewer.'}
            </p>
          )}
          {isFailed && resultObj?.error && (
            <pre className="approval-error-box">{resultObj.error}</pre>
          )}
          {status === 'approved' && resultObj && (
            <>
              <button className="btn-expand" onClick={() => setExpanded(!expanded)}>
                {expanded ? 'Hide execution result' : 'Show execution result'}
              </button>
              {expanded && (
                <pre className="tool-params">{JSON.stringify(resultObj, null, 2)}</pre>
              )}
            </>
          )}
        </div>
      </div>
    );
  }

  if (type === 'final_response') {
    return (
      <div className="agent-msg agent-msg-final">
        <span className="agent-msg-icon">{EventIcons.final_response}</span>
        <div className="agent-msg-body">
          <span className="agent-msg-label">DevOps Mentor</span>
          <div className="agent-response-text">{data?.message}</div>
        </div>
      </div>
    );
  }

  if (type === 'error') {
    return (
      <div className="agent-msg agent-msg-error">
        <span className="agent-msg-icon">{EventIcons.error}</span>
        <div className="agent-msg-body">
          <span className="agent-msg-label">Error</span>
          <p>{data?.message || 'An unexpected error occurred.'}</p>
        </div>
      </div>
    );
  }

  return null;
}

function AgentThread({
  requestedPrompt,
  requestedServiceId,
  activeServiceName,
  projects,
  onSelectService,
}) {
  const [inputOverride, setInputOverride] = useState(null);
  const input = inputOverride?.key === requestedPrompt ? inputOverride.value : requestedPrompt;
  const setInput = (value) => setInputOverride({ key: requestedPrompt, value });
  const [history, setHistory] = useState([]);
  const [loadingHistory, setLoadingHistory] = useState(true);
  const [confirmClear, setConfirmClear] = useState(false);
  const [currentEvents, setCurrentEvents] = useState([]);
  const [isStreaming, setIsStreaming] = useState(false);
  const [actionStatuses, setActionStatuses] = useState({});
  const [quotaCooldown, setQuotaCooldown] = useState(null);
  const messagesEndRef = useRef(null);
  const inputRef = useRef(null);
  const actionMetaRef = useRef({});
  const resumedActionIdsRef = useRef(new Set());
  const isStreamingRef = useRef(false);
  const quotaRetryCountRef = useRef(0);

  useEffect(() => {
    if (requestedPrompt) {
      inputRef.current?.focus();
    }
  }, [requestedPrompt]);

  useEffect(() => {
    if (messagesEndRef.current) {
      messagesEndRef.current.scrollIntoView({ behavior: 'smooth' });
    }
  }, [history, currentEvents]);

  // Load persisted unique chat thread for this service (or general workspace)
  useEffect(() => {
    let cancelled = false;

    const loadPersistedThread = async () => {
      try {
        const rows = await api.getAgentHistory(requestedServiceId);
        if (cancelled || !Array.isArray(rows)) return;

        const restored = rows.map((row) => ({
          role: row.role,
          content: row.content,
          events: row.events || undefined,
        }));
        setHistory(restored);

        // Hydrate approval card states; mark already-decided cards so reloading never re-triggers old continuations
        let lastUserPrompt = '';
        const historicalApprovals = [];
        for (const item of restored) {
          if (item.role === 'user' && item.content) {
            lastUserPrompt = item.content;
          } else if (item.role === 'agent' && item.events) {
            for (const ev of item.events) {
              if (ev.type === 'approval_required' && ev.data?.action_id) {
                historicalApprovals.push({
                  actionId: ev.data.action_id,
                  toolName: ev.data.tool_name,
                  prompt: lastUserPrompt,
                });
              }
            }
          }
        }

        for (const entry of historicalApprovals) {
          if (cancelled) return;
          try {
            const actionData = await api.getApprovalStatus(entry.actionId);
            if (cancelled || !actionData) continue;
            if (actionData.status === 'pending') {
              actionMetaRef.current[entry.actionId] = {
                prompt: entry.prompt,
                toolName: entry.toolName,
              };
            } else {
              resumedActionIdsRef.current.add(entry.actionId);
            }
            setActionStatuses((prev) => ({ ...prev, [entry.actionId]: actionData }));
          } catch {
            // Keep historical card if status lookup fails
          }
        }
      } catch {
        // Leave empty chat if history load fails
      } finally {
        if (!cancelled) setLoadingHistory(false);
      }
    };

    loadPersistedThread();

    return () => {
      cancelled = true;
    };
  }, [requestedServiceId]);

  const streamAgentMessage = useCallback(
    async (
      promptToSend,
      {
        appendUserTurn = true,
        rootPrompt = promptToSend,
        noticeText = null,
        persistUserTurn = true,
      } = {}
    ) => {
      if (!promptToSend?.trim() || isStreamingRef.current) return;

      isStreamingRef.current = true;
      setIsStreaming(true);

      if (appendUserTurn) {
        setHistory((prev) => [...prev, { role: 'user', content: promptToSend }]);
      } else if (noticeText) {
        setHistory((prev) => [...prev, { role: 'system_notice', content: noticeText }]);
      }
      setCurrentEvents([]);

      const streamAccumulator = [];

      try {
        const response = await api.runAgent(promptToSend, {
          project_id: requestedServiceId,
          persist_user_turn: persistUserTurn,
          system_notice: persistUserTurn ? null : noticeText,
        });

        if (!response.ok) {
          let errMsg = `Request failed with status ${response.status}`;
          try {
            const errJson = await response.json();
            errMsg = errJson.detail || errMsg;
          } catch {
            const errText = await response.text();
            if (errText) errMsg = errText;
          }
          throw new Error(errMsg);
        }

        const reader = response.body.getReader();
        const decoder = new TextDecoder();
        let buffer = '';
        let currentEventType = null;

        while (true) {
          const { done, value } = await reader.read();
          if (done) break;

          buffer += decoder.decode(value, { stream: true });
          const lines = buffer.split('\n');
          buffer = lines.pop() || '';

          for (const line of lines) {
            const trimmed = line.trim();
            if (trimmed.startsWith('event:')) {
              currentEventType = trimmed.slice(6).trim();
            } else if (trimmed.startsWith('data:')) {
              const rawJson = trimmed.slice(5).trim();
              try {
                const payload = JSON.parse(rawJson);
                const eventType = currentEventType || payload.type || 'message';
                const eventData = payload.data !== undefined ? payload.data : payload;
                const newEvent = { type: eventType, data: eventData };

                if (eventType === 'approval_required' && eventData?.action_id) {
                  actionMetaRef.current[eventData.action_id] = {
                    prompt: rootPrompt,
                    toolName: eventData.tool_name,
                  };
                }

                streamAccumulator.push(newEvent);
                setCurrentEvents([...streamAccumulator]);
              } catch {
                // Ignore partial JSON
              }
              currentEventType = null;
            }
          }
        }

        if (streamAccumulator.length > 0) {
          setHistory((prev) => [...prev, { role: 'agent', events: streamAccumulator }]);
        }
        setCurrentEvents([]);

        const quotaError = streamAccumulator.find(
          (ev) =>
            ev.type === 'error' &&
            /ai quota was reached/i.test(ev.data?.message || '') &&
            !/daily quota/i.test(ev.data?.message || '')
        );
        if (quotaError && quotaRetryCountRef.current < 2) {
          quotaRetryCountRef.current += 1;
          setQuotaCooldown({
            secondsLeft: 60,
            prompt: promptToSend,
            rootPrompt,
            noticeText: 'Waited 60s for AI quota reset — retrying automatically',
          });
        } else if (!quotaError) {
          quotaRetryCountRef.current = 0;
        }
      } catch (err) {
        const errorEvent = {
          type: 'error',
          data: { message: `Connection error: ${err.message}` },
        };
        setHistory((prev) => [...prev, { role: 'agent', events: [errorEvent] }]);
        setCurrentEvents([]);
        if (
          /429|quota|rate limit/i.test(err.message || '') &&
          !/daily quota/i.test(err.message || '') &&
          quotaRetryCountRef.current < 2
        ) {
          quotaRetryCountRef.current += 1;
          setQuotaCooldown({
            secondsLeft: 60,
            prompt: promptToSend,
            rootPrompt,
            noticeText: 'Waited 60s for AI quota reset — retrying automatically',
          });
        }
      } finally {
        isStreamingRef.current = false;
        setIsStreaming(false);
      }
    },
    [requestedServiceId]
  );

  const pendingActionIds = useMemo(() => {
    const ids = [];
    for (const item of history) {
      if (item.role !== 'agent' || !item.events) continue;
      for (const ev of item.events) {
        const actionId = ev.type === 'approval_required' ? ev.data?.action_id : null;
        if (!actionId) continue;
        const tracked = actionStatuses[actionId];
        if (!tracked || tracked.status === 'pending') {
          ids.push(actionId);
        }
      }
    }
    return [...new Set(ids)];
  }, [history, actionStatuses]);

  useEffect(() => {
    if (pendingActionIds.length === 0) return;

    let cancelled = false;

    const pollPendingActions = async () => {
      for (const actionId of pendingActionIds) {
        if (cancelled) return;
        try {
          const actionData = await api.getApprovalStatus(actionId);
          if (cancelled || !actionData) continue;

          setActionStatuses((prev) => {
            const existing = prev[actionId];
            if (
              existing &&
              existing.status === actionData.status &&
              existing.reviewed_at === actionData.reviewed_at
            ) {
              return prev;
            }
            return { ...prev, [actionId]: actionData };
          });

          if (
            actionData.status === 'rejected' ||
            (actionData.status === 'approved' && actionData.result?.success === false)
          ) {
            resumedActionIdsRef.current.add(actionId);
          }
        } catch {
          // Transient polling error — retry on next interval
        }
      }
    };

    const initialTimer = setTimeout(pollPendingActions, 150);
    const interval = setInterval(pollPendingActions, 2500);

    return () => {
      cancelled = true;
      clearTimeout(initialTimer);
      clearInterval(interval);
    };
  }, [pendingActionIds]);

  useEffect(() => {
    if (isStreaming) return;

    const readyEntry = Object.entries(actionStatuses).find(
      ([actionId, actionData]) =>
        actionData?.status === 'approved' &&
        actionData.result?.success !== false &&
        !resumedActionIdsRef.current.has(actionId)
    );
    if (!readyEntry) return;

    const [actionId, actionData] = readyEntry;

    const timer = setTimeout(() => {
      if (isStreamingRef.current || resumedActionIdsRef.current.has(actionId)) return;
      resumedActionIdsRef.current.add(actionId);

      const meta = actionMetaRef.current[actionId] || {};
      const compactResult = JSON.stringify(actionData.result || {}).slice(0, 600);
      const continuationPrompt = [
        `Human approved action "${actionData.tool_name}" (ID ${actionId}), which has already executed with result: ${compactResult}.`,
        meta.prompt ? `Original user request: ${meta.prompt}` : '',
        `Do NOT re-run "${actionData.tool_name}". Complete any remaining unexecuted steps from the original request, or briefly confirm completion to the user.`,
      ]
        .filter(Boolean)
        .join(' ');

      streamAgentMessage(continuationPrompt, {
        appendUserTurn: false,
        persistUserTurn: false,
        rootPrompt: meta.prompt || continuationPrompt,
        noticeText: `Approved ${actionData.tool_name} — continuing automatically`,
      });
    }, 0);

    return () => clearTimeout(timer);
  }, [actionStatuses, isStreaming, streamAgentMessage]);

  useEffect(() => {
    if (!quotaCooldown) return;

    if (quotaCooldown.secondsLeft > 0) {
      const tickTimer = setTimeout(() => {
        setQuotaCooldown((prev) =>
          prev ? { ...prev, secondsLeft: prev.secondsLeft - 1 } : null
        );
      }, 1000);
      return () => clearTimeout(tickTimer);
    }

    const retryTarget = quotaCooldown;
    const retryTimer = setTimeout(() => {
      setQuotaCooldown(null);
      if (!isStreamingRef.current) {
        streamAgentMessage(retryTarget.prompt, {
          appendUserTurn: false,
          persistUserTurn: false,
          rootPrompt: retryTarget.rootPrompt,
          noticeText: retryTarget.noticeText,
        });
      }
    }, 0);
    return () => clearTimeout(retryTimer);
  }, [quotaCooldown, streamAgentMessage]);

  const handleSubmit = async (e) => {
    if (e) e.preventDefault();
    if (!input.trim() || isStreaming) return;

    const userMessage = input.trim();
    setInput('');
    setQuotaCooldown(null);
    quotaRetryCountRef.current = 0;
    await streamAgentMessage(userMessage, {
      appendUserTurn: true,
      persistUserTurn: true,
      rootPrompt: userMessage,
    });
  };

  const handleClearThread = async () => {
    if (isStreaming) return;
    if (!confirmClear) {
      setConfirmClear(true);
      return;
    }
    try {
      await api.clearAgentHistory(requestedServiceId);
      setHistory([]);
      setCurrentEvents([]);
      setQuotaCooldown(null);
      setActionStatuses({});
      actionMetaRef.current = {};
      resumedActionIdsRef.current = new Set();
    } finally {
      setConfirmClear(false);
    }
  };

  const quickPrompts = [
    'Provision a new Redis cache for the student-portal project',
    'What pods are running in the default namespace?',
    'Check ArgoCD sync status for idp-backend',
    'Estimate cost for 3 replicas with postgres DB',
  ];

  const handleQuickPrompt = (prompt) => {
    setInput(prompt);
    inputRef.current?.focus();
  };

  const hasMessages = history.length > 0 || currentEvents.length > 0;

  return (
    <div className="agent-page-container fade-in">
      <div className="agent-page-header">
        <div className="agent-page-title">
          <div className="agent-page-avatar">
            <svg width="32" height="32" viewBox="0 0 32 32" fill="none" xmlns="http://www.w3.org/2000/svg">
              <circle cx="16" cy="16" r="14" stroke="#ffffff" strokeWidth="2.5" />
              <path d="M16 4C9.37258 4 4 9.37258 4 16C4 22.6274 9.37258 28 16 28C22.6274 28 28 22.6274 28 16C28 12.5 26.5 9 24 6.5C21.5 4 18.5 4 16 4Z" fill="#ffffff" />
              <circle cx="18.5" cy="14.5" r="9.5" fill="#000000" />
            </svg>
          </div>
          <div>
            <h2>DevOps AI Agent</h2>
            <span className="agent-status">
              {isStreaming ? (
                <><span className="status-dot streaming" /> Streaming...</>
              ) : (
                <><span className="status-dot online" /> Online</>
              )}
              {activeServiceName ? ` • Service: ${activeServiceName}` : ' • General Workspace'}
            </span>
          </div>
        </div>

        <div className="agent-header-controls">
          <label className="agent-service-switcher">
            <span>Chat Thread</span>
            <select
              className="agent-service-select"
              value={requestedServiceId || ''}
              onChange={(e) => onSelectService(e.target.value)}
              disabled={isStreaming}
            >
              <option value="">General Workspace</option>
              {projects.map((proj) => (
                <option key={proj.id} value={proj.id}>
                  {proj.service_name}
                </option>
              ))}
            </select>
          </label>

          {history.length > 0 && (
            confirmClear ? (
              <>
                <button
                  type="button"
                  className="agent-clear-btn confirm"
                  onClick={handleClearThread}
                  disabled={isStreaming}
                >
                  Confirm Clear
                </button>
                <button
                  type="button"
                  className="agent-clear-btn"
                  onClick={() => setConfirmClear(false)}
                  disabled={isStreaming}
                >
                  Cancel
                </button>
              </>
            ) : (
              <button
                type="button"
                className="agent-clear-btn"
                onClick={handleClearThread}
                disabled={isStreaming}
              >
                Clear Chat
              </button>
            )
          )}
        </div>
      </div>

      <div className="agent-page-messages">
        {loadingHistory && (
          <div className="agent-history-loading">Loading saved conversation...</div>
        )}

        {!loadingHistory && !hasMessages && (
          <div className="agent-empty-state">
            <div className="agent-empty-icon">
              <svg width="64" height="64" viewBox="0 0 32 32" fill="none" xmlns="http://www.w3.org/2000/svg">
                <circle cx="16" cy="16" r="14" stroke="#6ee7b7" strokeWidth="2" />
                <path d="M16 4C9.37258 4 4 9.37258 4 16C4 22.6274 9.37258 28 16 28C22.6274 28 28 22.6274 28 16C28 12.5 26.5 9 24 6.5C21.5 4 18.5 4 16 4Z" fill="#6ee7b7" />
                <circle cx="18.5" cy="14.5" r="9.5" fill="#0b0f19" />
              </svg>
            </div>
            <h3>DevSecOps AI Mentor</h3>
            <p>
              {activeServiceName
                ? `Dedicated persistent chat for ${activeServiceName}. Conversations here are saved and isolated from other services.`
                : 'I am your AI agent that can provision infrastructure, write and commit GitHub action pipelines, and debug deployments. How can I help you today?'}
            </p>
            <div className="quick-prompts">
              {quickPrompts.map((prompt, i) => (
                <button
                  key={i}
                  className="quick-prompt-btn"
                  onClick={() => handleQuickPrompt(prompt)}
                >
                  {prompt}
                </button>
              ))}
            </div>
          </div>
        )}

        {/* History Turns */}
        {history.map((item, idx) => {
          if (item.role === 'user') {
            return (
              <div key={`msg-${idx}`} className="agent-msg agent-msg-user">
                <span className="agent-msg-icon">{EventIcons.user}</span>
                <div className="agent-msg-body">
                  <span className="agent-msg-label">You</span>
                  <p>{item.content}</p>
                </div>
              </div>
            );
          }
          if (item.role === 'system_notice') {
            return (
              <div key={`notice-${idx}`} className="agent-system-notice">
                <span>{item.content}</span>
              </div>
            );
          }
          if (item.role === 'agent' && item.events) {
            return item.events.map((ev, evIdx) => (
              <AgentMessage
                key={`hist-${idx}-${evIdx}`}
                event={ev}
                actionStatus={ev.data?.action_id ? actionStatuses[ev.data.action_id] : undefined}
              />
            ));
          }
          return null;
        })}

        {/* Active Streaming Turn */}
        {currentEvents.map((event, i) => (
          <AgentMessage key={`active-${i}`} event={event} />
        ))}

        {quotaCooldown && (
          <div className="agent-msg agent-msg-cooldown">
            <span className="agent-msg-icon">{EventIcons.thinking}</span>
            <div className="agent-msg-body">
              <span className="agent-msg-label">Quota Cooldown (1 min)</span>
              <p>
                AI quota reached — retrying automatically in{' '}
                <strong>{quotaCooldown.secondsLeft}s</strong> without another prompt...
              </p>
              <button
                type="button"
                className="btn-expand cooldown-cancel-btn"
                onClick={() => setQuotaCooldown(null)}
              >
                Cancel auto-retry
              </button>
            </div>
          </div>
        )}

        <div ref={messagesEndRef} />
      </div>

      <form className="agent-page-input" onSubmit={handleSubmit}>
        <input
          ref={inputRef}
          type="text"
          value={input}
          onChange={(e) => setInput(e.target.value)}
          placeholder={
            activeServiceName
              ? `Message AI Mentor about ${activeServiceName}...`
              : 'Message the DevOps AI agent...'
          }
          disabled={isStreaming}
        />
        <button type="submit" disabled={isStreaming || !input.trim()}>
          {isStreaming ? (
            <svg width="20" height="20" viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="2" strokeLinecap="round" strokeLinejoin="round" style={{ animation: 'pulse-dot 1.2s infinite' }}>
              <circle cx="12" cy="12" r="10" />
              <path d="M12 2a10 10 0 0 1 10 10" />
            </svg>
          ) : (
            <svg width="20" height="20" viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="2" strokeLinecap="round" strokeLinejoin="round">
              <line x1="22" y1="2" x2="11" y2="13" />
              <polygon points="22 2 15 22 11 13 2 9 22 2" />
            </svg>
          )}
        </button>
      </form>
    </div>
  );
}

export default function AgentPage() {
  const [searchParams] = useSearchParams();
  const navigate = useNavigate();
  const requestedPrompt = searchParams.get('prompt') || '';
  const requestedServiceId = searchParams.get('serviceId') || null;
  const requestedServiceName = searchParams.get('serviceName') || '';
  const [projects, setProjects] = useState([]);

  useEffect(() => {
    let active = true;
    api
      .listProjects()
      .then((data) => {
        if (active && Array.isArray(data)) {
          setProjects(data);
        }
      })
      .catch(() => {});
    return () => {
      active = false;
    };
  }, []);

  const activeServiceName = useMemo(() => {
    if (!requestedServiceId) return '';
    const match = projects.find((p) => p.id === requestedServiceId);
    return match?.service_name || requestedServiceName;
  }, [projects, requestedServiceId, requestedServiceName]);

  const handleSelectService = useCallback(
    (nextServiceId) => {
      if (!nextServiceId) {
        navigate('/agent');
        return;
      }
      const match = projects.find((p) => p.id === nextServiceId);
      const name = match?.service_name || '';
      navigate(
        `/agent?serviceId=${encodeURIComponent(nextServiceId)}${
          name ? `&serviceName=${encodeURIComponent(name)}` : ''
        }`
      );
    },
    [navigate, projects]
  );

  return (
    <AgentThread
      key={requestedServiceId || 'general'}
      requestedPrompt={requestedPrompt}
      requestedServiceId={requestedServiceId}
      activeServiceName={activeServiceName}
      projects={projects}
      onSelectService={handleSelectService}
    />
  );
}
