import React from 'react';

export function TracePanel({ trace, onCiteClick }) {
  if (!trace) {
    return (
      <div style={{ color: '#64748b', fontSize: 12.5, padding: 12 }}>
        Send a support message to inspect the live execution trace: retrieved policy chunks with
        TF-IDF scores, tool JSON inputs/outputs, deterministic calculation steps, grounding verification,
        security scans, and step latencies.
      </div>
    );
  }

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
          <span className="lbl">Steps / Loop Cap</span>
          <span className="val">{trace.steps_used} / {trace.max_steps}</span>
          <span className="lbl">Total Latency</span>
          <span className="val">{trace.total_duration_ms} ms</span>
          <span className="lbl">Provider / Model</span>
          <span className="val">{trace.provider} ({trace.model})</span>
          <span className="lbl">Tokens (In / Out / Total)</span>
          <span className="val">
            {trace.tokens?.input ?? 0} / {trace.tokens?.output ?? 0} / {trace.tokens?.total ?? 0}
          </span>
          <span className="lbl">Estimated USD Cost</span>
          <span className="val">
            {trace.estimated_cost_usd !== null && trace.estimated_cost_usd !== undefined
              ? `$${trace.estimated_cost_usd.toFixed(6)}`
              : 'N/A (local)'}
          </span>
          <span className="lbl">Grounding Check</span>
          <span className="val" style={{ color: trace.grounding_check?.is_grounded ? '#047857' : '#be123c' }}>
            {trace.grounding_check?.is_grounded ? '✓ Grounded' : '✗ Blocked'} ({trace.grounding_check?.cited_count ?? 0} cites)
          </span>
        </div>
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
        {(trace.retrieved_chunks || []).map((c) => (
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
                score {c.score} · p{c.precedence}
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
        ))}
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
