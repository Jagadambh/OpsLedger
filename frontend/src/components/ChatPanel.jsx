import React, { useEffect, useRef } from 'react';
import { RefundBreakdownCard } from './RefundBreakdownCard.jsx';

function renderInline(text) {
  const parts = text.split(/(\*\*[^*]+\*\*|`[^`]+`)/g);
  return parts.map((part, i) => {
    if (part.startsWith('**') && part.endsWith('**')) {
      return <strong key={i}>{part.slice(2, -2)}</strong>;
    }
    if (part.startsWith('`') && part.endsWith('`')) {
      return <code key={i}>{part.slice(1, -1)}</code>;
    }
    return <React.Fragment key={i}>{part}</React.Fragment>;
  });
}

function RichText({ text }) {
  if (!text) return null;
  const blocks = text.split(/\n{2,}/);
  return (
    <div className="rich-text">
      {blocks.map((block, bIdx) => {
        const lines = block.split('\n').filter((l) => l.trim() !== '');
        if (lines.length === 0) return null;
        if (lines[0].startsWith('### ')) {
          return (
            <div key={bIdx}>
              <h3>{renderInline(lines[0].slice(4))}</h3>
              {lines.slice(1).length > 0 && (
                <ul>
                  {lines.slice(1).map((l, i) => (
                    <li key={i}>{renderInline(l.replace(/^[-*]\s+/, ''))}</li>
                  ))}
                </ul>
              )}
            </div>
          );
        }
        if (lines.every((l) => l.trim().startsWith('- ') || l.trim().startsWith('* '))) {
          return (
            <ul key={bIdx}>
              {lines.map((l, i) => (
                <li key={i}>{renderInline(l.trim().slice(2))}</li>
              ))}
            </ul>
          );
        }
        return (
          <p key={bIdx}>
            {lines.map((l, i) => (
              <React.Fragment key={i}>
                {i > 0 && <br />}
                {renderInline(l)}
              </React.Fragment>
            ))}
          </p>
        );
      })}
    </div>
  );
}

export function ChatPanel({
  messages,
  loading,
  input,
  onInputChange,
  onSend,
  onOpenApproval,
  onWithdrawApproval,
  withdrawBusy = false,
  onCiteClick,
  roleView = 'staff',
  onSwitchToStaff,
}) {
  const endRef = useRef(null);
  useEffect(() => {
    endRef.current?.scrollIntoView({ behavior: 'smooth' });
  }, [messages, loading]);

  const handleSubmit = (e) => {
    e.preventDefault();
    if (!input.trim() || loading) return;
    onSend(input.trim());
  };

  return (
    <>
      <div className="chat-messages">
        {messages.length === 0 ? (
          <div className="empty-state">
            <h3>Welcome to OpsLedger Support Agent</h3>
            <p>
              Ask about conflicting operational policies, check order/shipment status (read-only),
              simulate Chaos Mode failures, test prompt-injection defense, or try a multi-turn
              refund workflow inside your isolated anonymous session.
            </p>
            <div className="principle-banner">
              AI understands · Policies decide · Backend calculates · Human approves · DB guarantees once
            </div>
          </div>
        ) : (
          messages.map((m, idx) => (
            <div key={idx} className={`msg ${m.role}`}>
              <div className="msg-role">
                {m.role === 'user' ? 'You' : 'OpsLedger Agent'}
                {m.intent && m.role === 'assistant' && (
                  <span className="badge badge-neutral" style={{ fontSize: 9.5 }}>
                    {m.intent}
                  </span>
                )}
                {m.read_only && m.role === 'assistant' && (
                  <span className="badge badge-escalate" style={{ fontSize: 9 }}>
                    read-only
                  </span>
                )}
                {m.status && m.role === 'assistant' && (
                  <span className="badge badge-neutral" style={{ fontSize: 9.5 }}>
                    {m.status.replace(/_/g, ' ')}
                  </span>
                )}
              </div>
              <div className="msg-bubble">
                <RichText text={m.content} />

                {m.injection_warnings && m.injection_warnings.length > 0 && (
                  <div className="alert alert-danger">
                    <strong>Prompt Injection Detected &amp; Blocked:</strong> Untrusted override instructions in{' '}
                    <code>{m.injection_warnings.map((w) => w.source).join(', ')}</code> were ignored.
                  </div>
                )}

                {m.abstained && (
                  <div className="alert alert-warning">
                    <strong>Honest Abstention (&ldquo;I don&apos;t know&rdquo;):</strong> Undocumented request
                    escalated to human support{m.escalation ? ` (${m.escalation.escalation_id})` : ''}.
                  </div>
                )}

                {m.execution && m.execution.retry_log && m.execution.retry_log.length > 0 && (
                  <div className="retry-list">
                    <div style={{ fontWeight: 700, fontSize: 11, color: '#475569', marginBottom: 4 }}>
                      Recovery &amp; Retry Timeline ({m.execution.attempts} attempt{m.execution.attempts > 1 ? 's' : ''})
                    </div>
                    {m.execution.retry_log.map((step, i) => (
                      <div
                        key={i}
                        className={`retry-item ${
                          step.outcome === 'recovered' || step.outcome === 'succeeded' || step.outcome === 'skipped_already_cancelled'
                            ? 'ok'
                            : ''
                        }`}
                      >
                        <strong>{step.step}</strong> (attempt {step.attempt}) — <code>{step.outcome}</code>
                        {step.backoff_seconds ? ` · backoff ${step.backoff_seconds}s` : ''}
                        <div style={{ fontSize: 11, color: '#334155' }}>{step.detail}</div>
                      </div>
                    ))}
                  </div>
                )}

                {m.eligibility && (
                  <RefundBreakdownCard
                    eligibility={m.eligibility}
                    approval={m.approval || null}
                    isEstimate={
                      m.status === 'estimate_read_only' ||
                      m.status === 'eligibility_checked' ||
                      m.intent === 'REFUND_ESTIMATE' ||
                      m.intent === 'REFUND_ELIGIBILITY_CHECK'
                    }
                    onOpenApproval={onOpenApproval}
                    onWithdrawApproval={onWithdrawApproval}
                    withdrawBusy={withdrawBusy}
                    onCiteClick={onCiteClick}
                    roleView={roleView}
                    onSwitchToStaff={onSwitchToStaff}
                  />
                )}

                {!m.eligibility && m.citations && m.citations.length > 0 && (
                  <div className="citation-row">
                    {m.citations.map((cit) => (
                      <button
                        key={cit}
                        type="button"
                        className="citation-chip"
                        onClick={() => onCiteClick(cit)}
                      >
                        [{cit}]
                      </button>
                    ))}
                  </div>
                )}
              </div>
            </div>
          ))
        )}

        {loading && (
          <div className="msg assistant">
            <div className="msg-bubble" style={{ display: 'flex', alignItems: 'center', gap: 8, color: '#475569' }}>
              <span className="spinner" /> Classifying intent, retrieving policies, and running deterministic tools…
            </div>
          </div>
        )}
        <div ref={endRef} />
      </div>

      <form className="chat-composer" onSubmit={handleSubmit}>
        <input
          className="chat-input"
          placeholder="Ask status (ORD-1002), policy conflict, or request a refund…"
          value={input}
          onChange={(e) => onInputChange(e.target.value)}
          disabled={loading}
        />
        <button type="submit" className="send-btn" disabled={loading || !input.trim()}>
          Send
        </button>
      </form>
    </>
  );
}
