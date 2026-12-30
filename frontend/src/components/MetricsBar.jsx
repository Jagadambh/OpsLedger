import React from 'react';

export function MetricsBar({ metrics, evalSummary }) {
  if (!metrics) return null;
  return (
    <div className="metrics-bar">
      <div className="metric-item">
        <span className="metric-label">Chat p50/p95:</span>
        <span className="metric-val">
          {metrics.chat_p50_latency_ms !== null && metrics.chat_p50_latency_ms !== undefined
            ? `${metrics.chat_p50_latency_ms}/${metrics.chat_p95_latency_ms} ms`
            : '—'}
        </span>
      </div>
      <div className="metric-item">
        <span className="metric-label">Exec p50/p95:</span>
        <span className="metric-val">
          {metrics.exec_p50_latency_ms !== null && metrics.exec_p50_latency_ms !== undefined
            ? `${metrics.exec_p50_latency_ms}/${metrics.exec_p95_latency_ms} ms`
            : '—'}
        </span>
      </div>
      <div className="metric-item">
        <span className="metric-label">Events:</span>
        <span className="metric-val">{metrics.total_requests}</span>
      </div>
      <div className="metric-item">
        <span className="metric-label">Tokens (In/Out):</span>
        <span className="metric-val">
          {metrics.total_input_tokens}/{metrics.total_output_tokens}
        </span>
      </div>
      <div className="metric-item">
        <span className="metric-label">Cost/Ticket:</span>
        <span className="metric-val">
          {metrics.avg_cost_usd_per_ticket !== null && metrics.avg_cost_usd_per_ticket !== undefined
            ? `$${metrics.avg_cost_usd_per_ticket.toFixed(6)}`
            : 'N/A (local)'}
        </span>
      </div>
      <div className="metric-item">
        <span className="metric-label">Tickets:</span>
        <span className="metric-val">{metrics.total_tickets ?? 0}</span>
      </div>
      <div className="metric-item">
        <span className="metric-label">Refunds:</span>
        <span className="metric-val">{metrics.successful_refund_count ?? 0}</span>
      </div>
      <div className="metric-item">
        <span className="metric-label">Dup Blocked:</span>
        <span className="metric-val">{metrics.prevented_duplicate_refund_count ?? 0}</span>
      </div>
      <div className="metric-item">
        <span className="metric-label">Fallbacks:</span>
        <span className="metric-val">{metrics.provider_fallback_count ?? 0}</span>
      </div>
      <div className="metric-item">
        <span className="metric-label">Grounding Fails:</span>
        <span className="metric-val">{metrics.grounding_failure_count ?? 0}</span>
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
      <span className="metric-note">Isolated anonymous session · Exact paise/Decimal math</span>
    </div>
  );
}
