import React from 'react';

export function MetricsBar({ metrics, evalSummary }) {
  if (!metrics) return null;
  return (
    <div className="metrics-bar">
      <div className="metric-item">
        <span className="metric-label">p50 Latency:</span>
        <span className="metric-val">
          {metrics.p50_latency_ms !== null ? `${metrics.p50_latency_ms} ms` : '—'}
        </span>
      </div>
      <div className="metric-item">
        <span className="metric-label">p95 Latency:</span>
        <span className="metric-val">
          {metrics.p95_latency_ms !== null ? `${metrics.p95_latency_ms} ms` : '—'}
        </span>
      </div>
      <div className="metric-item">
        <span className="metric-label">Tickets:</span>
        <span className="metric-val">{metrics.total_requests}</span>
      </div>
      <div className="metric-item">
        <span className="metric-label">Tokens (In/Out/Tot):</span>
        <span className="metric-val">
          {metrics.total_input_tokens}/{metrics.total_output_tokens}/{metrics.total_tokens}
        </span>
      </div>
      <div className="metric-item">
        <span className="metric-label">Avg LLM Cost/Ticket:</span>
        <span className="metric-val">
          {metrics.avg_cost_usd_per_llm_ticket !== null && metrics.avg_cost_usd_per_llm_ticket !== undefined
            ? `$${metrics.avg_cost_usd_per_llm_ticket.toFixed(6)}`
            : 'N/A (local)'}
        </span>
      </div>
      {evalSummary && evalSummary.available && (
        <div className="metric-item">
          <span className="metric-label">Evals:</span>
          <span className="metric-val" style={{ color: '#047857' }}>
            {evalSummary.report.mandatory_passed}/{evalSummary.report.mandatory_cases} core ·{' '}
            {evalSummary.report.total_passed}/{evalSummary.report.total_cases} total
          </span>
        </div>
      )}
      <span className="metric-note">
        Rules run in Python backend · Exact paise/Decimal math
      </span>
    </div>
  );
}
