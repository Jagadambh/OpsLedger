import React from 'react';

const GROUNDING_BADGE = {
  verified: { label: 'Verified', cls: 'badge-full' },
  unsupported_claim: { label: 'Unsupported Claim', cls: 'badge-ineligible' },
  numerical_mismatch: { label: 'Numerical Mismatch', cls: 'badge-ineligible' },
  invalid_citation: { label: 'Invalid Citation', cls: 'badge-ineligible' },
  insufficient_evidence: { label: 'Insufficient Evidence', cls: 'badge-partial' },
};

export function TracePanel({ trace, onCiteClick }) {
  if (!trace) {
    return (
      <div style={{ color: '#64748b', fontSize: 12.5, padding: 12 }}>
        Send a support message to inspect the live execution trace: detected intent, selected tools,
        retrieved policy chunks with scores &amp; precedence, grounding status, refund math, approval
        lifecycle, provider/tokens, retries, and step latencies.
      </div>
    );
  }

  const gStatus = trace.grounding_check?.status || (trace.grounding_check?.is_grounded ? 'verified' : 'invalid_citation');
  const gBadge = GROUNDING_BADGE[gStatus] || { label: gStatus, cls: 'badge-neutral' };

  return (
    <div>
      <div className="trace-card">
        <h4>
          <span>Run Summary</span>
          <span className="badge badge-neutral">{trace.final_status}</span>
        </h4>
        <div className="money-grid" style={{ fontSize: 11.5 }}>
          <span className="lbl">Trace ID</span>
          <span className="val">{trace.trace_id}</span>
          {trace.original_message && (
            <>
              <span className="lbl">Original Message</span>
              <span className="val" style={{ fontSize: 10.5, fontFamily: 'inherit', wordBreak: 'break-word' }}>
                {trace.original_message}
              </span>
            </>
          )}
          <span className="lbl">Detected Intent</span>
          <span className="val">{trace.intent?.intent || '—'}</span>
          <span className="lbl">Confidence</span>
          <span className="val">
            {trace.classification_confidence !== undefined && trace.classification_confidence !== null
              ? `${Math.round(trace.classification_confidence * 100)}%`
              : (trace.intent?.confidence ? `${Math.round(trace.intent.confidence * 100)}%` : '—')}
          </span>
          <span className="lbl">Classification</span>
          <span className="val">{trace.intent?.read_only ? 'Read-Only (no approval)' : 'Action Request'}</span>
          <span className="lbl">Selected Tools</span>
          <span className="val" style={{ fontSize: 10.5 }}>
            {(trace.selected_tools || []).length ? trace.selected_tools.join(', ') : 'none'}
          </span>
          <span className="lbl">Approval Status</span>
          <span className="val">{trace.approval_status || 'none'}</span>
          {trace.withdrawal && (
            <>
              <span className="lbl">Withdrawal Result</span>
              <span className="val">{trace.withdrawal.outcome}</span>
            </>
          )}
          {trace.escalation_reason && (
            <>
              <span className="lbl">Escalation Reason</span>
              <span className="val" style={{ color: '#b45309' }}>{trace.escalation_reason}</span>
            </>
          )}
          <span className="lbl">Steps / Loop Cap</span>
          <span className="val">{trace.steps_used} / {trace.max_steps}</span>
          <span className="lbl">Chat Latency</span>
          <span className="val">{trace.total_duration_ms} ms</span>
          {trace.execution && (
            <>
              <span className="lbl">Exec Latency</span>
              <span className="val">{trace.execution.execution_latency_ms} ms</span>
            </>
          )}
          <span className="lbl">Actual Provider</span>
          <span className="val">
            {trace.verified_live_llm ? `gemini (${trace.model})` : `deterministic (${trace.model})`}
          </span>
          <span className="lbl">Tokens (In / Out / Tot)</span>
          <span className="val">
            {trace.tokens?.input ?? 0} / {trace.tokens?.output ?? 0} / {trace.tokens?.total ?? 0}
          </span>
          <span className="lbl">Estimated USD Cost</span>
          <span className="val">
            {trace.estimated_cost_usd !== null && trace.estimated_cost_usd !== undefined
              ? `$${trace.estimated_cost_usd.toFixed(6)}`
              : 'N/A (local)'}
          </span>
          <span className="lbl">Grounding Verification</span>
          <span className="val">
            <span className={`badge ${gBadge.cls}`}>{gBadge.label}</span>
          </span>
        </div>
        {trace.fallback_note && (
          <div className="alert alert-warning" style={{ marginTop: 8, fontSize: 11 }}>
            <strong>Fallback Note:</strong> {trace.fallback_note}
          </div>
        )}
        {trace.grounding_check?.issues && trace.grounding_check.issues.length > 0 && (
          <div className="alert alert-danger" style={{ marginTop: 8, fontSize: 11 }}>
            <strong>Grounding Issues:</strong>
            {trace.grounding_check.issues.map((iss, idx) => (
              <div key={idx}>• {iss}</div>
            ))}
          </div>
        )}
      </div>

      {trace.injection_warnings && trace.injection_warnings.length > 0 && (
        <div className="alert alert-danger" style={{ marginBottom: 10 }}>
          <strong>Prompt Injection Blocked:</strong>
          {trace.injection_warnings.map((w, i) => (
            <div key={i} style={{ marginTop: 4, fontSize: 11 }}>
              Source: <code>{w.source}</code> · Rules: {w.matched_rules.join(', ')}
            </div>
          ))}
        </div>
      )}

      {trace.execution && trace.execution.retry_log && trace.execution.retry_log.length > 0 && (
        <div className="trace-card">
          <h4>
            <span>Execution Retries ({trace.execution.attempts})</span>
            <span className="badge badge-neutral">{trace.execution.status}</span>
          </h4>
          {trace.execution.retry_log.map((step, i) => (
            <div
              key={i}
              className={`retry-item ${
                step.outcome === 'recovered' || step.outcome === 'succeeded' || step.outcome === 'skipped_already_cancelled'
                  ? 'ok'
                  : ''
              }`}
            >
              <strong>{step.step}</strong> (attempt {step.attempt}) — <code>{step.outcome}</code>
              {step.duration_ms ? ` · ${step.duration_ms} ms` : ''}
              <div style={{ fontSize: 11 }}>{step.detail}</div>
            </div>
          ))}
        </div>
      )}

      <div className="trace-card">
        <h4><span>Step Timings ({trace.steps?.length || 0})</span></h4>
        {(trace.steps || []).map((st) => (
          <div key={st.step_number} className="step-row">
            <span>
              <span className="mono" style={{ color: '#64748b' }}>#{st.step_number}</span>{' '}
              <strong>{st.name}</strong>
            </span>
            <span className="mono">{st.duration_ms} ms</span>
          </div>
        ))}
      </div>

      {trace.calculation_steps && trace.calculation_steps.length > 0 && (
        <div className="trace-card">
          <h4><span>Deterministic Refund Math</span></h4>
          {trace.calculation_steps.map((line, i) => (
            <div key={i} className="mono" style={{ fontSize: 11, padding: '2px 0', color: '#1e293b' }}>
              {i + 1}. {line}
            </div>
          ))}
        </div>
      )}

      <div className="trace-card">
        <h4><span>Retrieved Policy Chunks ({trace.retrieved_chunks?.length || 0})</span></h4>
        {(!trace.retrieved_chunks || trace.retrieved_chunks.length === 0) ? (
          <div style={{ fontSize: 11.5, color: '#64748b' }}>
            No policy chunks retrieved (read-only lookup or insufficient relevance/coverage).
          </div>
        ) : (
          trace.retrieved_chunks.map((c) => (
            <div key={c.citation} style={{ padding: '6px 0', borderBottom: '1px dashed #e2e8f0' }}>
              <div style={{ display: 'flex', justifyContent: 'space-between', alignItems: 'center', gap: 6 }}>
                <button
                  type="button"
                  className="citation-chip"
                  onClick={() => onCiteClick && onCiteClick(c.citation)}
                >
                  [{c.citation}]
                </button>
                <span className="mono" style={{ fontSize: 10.5, color: '#475569' }}>
                  score {c.score} · cov {Math.round((c.term_coverage || 0) * 100)}% · p{c.precedence}
                </span>
              </div>
              <div style={{ fontSize: 11.5, fontWeight: 600, marginTop: 3 }}>
                {c.title} — {c.section_title}
                {c.is_superseded && (
                  <span className="badge badge-partial" style={{ marginLeft: 6, fontSize: 9 }}>
                    Superseded by {c.superseded_by.join(', ')}
                  </span>
                )}
              </div>
              <div style={{ fontSize: 11, color: '#64748b', marginTop: 2 }}>{c.excerpt}</div>
            </div>
          ))
        )}
      </div>

      {trace.tool_calls && trace.tool_calls.length > 0 && (
        <div className="trace-card">
          <h4><span>Tool Calls (JSON)</span></h4>
          {trace.tool_calls.map((tc, i) => (
            <div key={i} style={{ marginBottom: 10 }}>
              <div style={{ display: 'flex', justifyContent: 'space-between', fontSize: 11.5 }}>
                <strong className="mono">{tc.tool}</strong>
                <span className="mono" style={{ color: '#64748b' }}>{tc.duration_ms} ms</span>
              </div>
              <pre className="json-view">{JSON.stringify({ input: tc.input, output: tc.output }, null, 2)}</pre>
            </div>
          ))}
        </div>
      )}
    </div>
  );
}
