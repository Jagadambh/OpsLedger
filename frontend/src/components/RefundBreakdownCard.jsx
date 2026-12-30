import React from 'react';

const STATUS_BADGE_MAP = {
  pending: { label: 'Pending Review', cls: 'badge-partial' },
  approved: { label: 'Approved', cls: 'badge-escalate' },
  rejected: { label: 'Rejected — No Refund', cls: 'badge-ineligible' },
  cancelled: { label: 'Withdrawn / Cancelled — No Refund', cls: 'badge-ineligible' },
  executed: { label: 'Executed & Committed', cls: 'badge-full' },
  expired: { label: 'Expired — Re-evaluate', cls: 'badge-ineligible' },
  invalidated: { label: 'Invalidated (Stale)', cls: 'badge-ineligible' },
  failed: { label: 'Failed — Escalated', cls: 'badge-ineligible' },
  pending_reconciliation: { label: 'Pending Reconciliation', cls: 'badge-partial' },
};

export function RefundBreakdownCard({
  eligibility,
  approval,
  isEstimate = false,
  onOpenApproval,
  onWithdrawApproval,
  withdrawBusy = false,
  onCiteClick,
  roleView = 'staff',
  onSwitchToStaff,
}) {
  if (!eligibility) return null;
  const f = eligibility.formatted_amounts || {};
  const isEligible = eligibility.eligibility_status === 'eligible';
  const badgeClass = !isEligible
    ? eligibility.eligibility_status.startsWith('escalate')
      ? 'badge-escalate'
      : 'badge-ineligible'
    : eligibility.refund_type === 'full'
      ? 'badge-full'
      : 'badge-partial';

  const badgeLabel = !isEligible
    ? eligibility.eligibility_status.replace('_', ' ')
    : `${eligibility.refund_type} refund`;

  const aprStatus = approval?.status;
  const canReview =
    !isEstimate &&
    isEligible &&
    approval &&
    (aprStatus === 'pending' || aprStatus === 'pending_reconciliation' || aprStatus === 'failed');
  const statusInfo = aprStatus ? STATUS_BADGE_MAP[aprStatus] || { label: aprStatus, cls: 'badge-neutral' } : null;

  return (
    <div
      className="breakdown-card"
      style={isEstimate ? { borderStyle: 'dashed', borderColor: '#6366f1', background: '#f8fafc' } : undefined}
    >
      <div className="breakdown-head">
        <div>
          <span className="breakdown-title mono">{eligibility.order_id}</span>{' '}
          <span style={{ color: '#475569', fontSize: 12 }}>— {eligibility.product_name}</span>
        </div>
        <div style={{ display: 'flex', gap: 6, flexWrap: 'wrap' }}>
          {isEstimate && (
            <span className="badge badge-escalate" style={{ fontSize: 10 }}>
              Estimate Only — No Approval
            </span>
          )}
          <span className={`badge ${badgeClass}`}>{badgeLabel}</span>
        </div>
      </div>

      <div className="money-grid">
        <span className="lbl">Customer Tier / Region</span>
        <span className="val" style={{ textTransform: 'capitalize' }}>
          {eligibility.account_tier} · {eligibility.region_code}
        </span>

        <span className="lbl">Days Since Delivery (Window)</span>
        <span className="val">
          {eligibility.days_since_delivery !== null
            ? `${eligibility.days_since_delivery}d (max ${eligibility.return_window_days}d)`
            : 'Pre-shipment'}
        </span>

        <span className="lbl">Original Product Price</span>
        <span className="val">{f.original_product_price}</span>

        <span className="lbl">Discount Applied</span>
        <span className="val">−{f.discount_applied}</span>

        <span className="lbl">Actual Merchandise Paid</span>
        <span className="val">{f.actual_merchandise_paid}</span>

        <span className="lbl">Original Delivery Charge</span>
        <span className="val">{f.original_delivery_charge}</span>

        <span className="lbl" style={{ fontWeight: 600 }}>Total Amount Paid</span>
        <span className="val">{f.total_paid}</span>

        <span className="sep" />

        <span className="lbl">Restocking Fee ({eligibility.restocking_fee_pct}%)</span>
        <span className={`val ${eligibility.restocking_fee_paise > 0 ? 'ded' : ''}`}>
          {eligibility.restocking_fee_paise > 0 ? `−${f.restocking_fee}` : '₹0 (Waived)'}
        </span>

        <span className="lbl">Non-Refundable Delivery Charge</span>
        <span className={`val ${eligibility.non_refundable_delivery_paise > 0 ? 'ded' : ''}`}>
          {eligibility.non_refundable_delivery_paise > 0 ? `−${f.non_refundable_delivery}` : '₹0'}
        </span>

        <span className="lbl">Total Deductions</span>
        <span className={`val ${eligibility.total_deductions_paise > 0 ? 'ded' : ''}`}>
          −{f.total_deductions}
        </span>

        <span className="sep" />

        <span className="total-lbl">Final Refund Amount</span>
        <span className="total-val" style={{ color: isEligible ? '#047857' : '#be123c' }}>
          {f.final_refund}
        </span>
      </div>

      {eligibility.applied_exemptions && eligibility.applied_exemptions.length > 0 && (
        <div className="exemption-list">
          {eligibility.applied_exemptions.map((ex) => (
            <span
              key={ex.code}
              className="exemption-chip"
              title={`${ex.reason} [${ex.citation}]`}
            >
              ✓ {ex.label} ({ex.citation})
            </span>
          ))}
        </div>
      )}

      {eligibility.deductions && eligibility.deductions.length > 0 && (
        <div className="deduction-note">
          {eligibility.deductions.map((d) => (
            <div key={d.code}>
              • <strong>{d.label}:</strong> {d.reason} [{d.citation}]
            </div>
          ))}
        </div>
      )}

      {eligibility.policy_references && eligibility.policy_references.length > 0 && (
        <div className="citation-row">
          {eligibility.policy_references.map((cit) => (
            <button
              key={cit}
              type="button"
              className="citation-chip"
              onClick={() => onCiteClick && onCiteClick(cit)}
            >
              [{cit}]
            </button>
          ))}
        </div>
      )}

      {approval && statusInfo && !canReview && (
        <div className="breakdown-actions">
          <span className="mono" style={{ fontSize: 10.5, color: '#64748b', marginRight: 'auto' }}>
            {approval.approval_id}
          </span>
          <span className={`badge ${statusInfo.cls}`}>{statusInfo.label}</span>
        </div>
      )}

      {isEstimate && !approval && (
        <div className="alert alert-info" style={{ marginTop: 10, fontSize: 11.5 }}>
          <strong>Read-only estimate:</strong> No refund request or approval was created.
          To submit for Ops Staff review, say <code>refund {eligibility.order_id}</code>.
        </div>
      )}

      {canReview && (
        roleView === 'customer' ? (
          <div className="alert alert-info" style={{ marginTop: 10, display: 'flex', alignItems: 'center', justifyContent: 'space-between', gap: 10, flexWrap: 'wrap' }}>
            <span>
              <strong>Submitted — {statusInfo ? statusInfo.label : 'Pending Ops Staff Review'}</strong>{' '}
              <span className="mono" style={{ fontSize: 11 }}>({approval.approval_id})</span>.
              Customers cannot self-approve refunds.
            </span>
            <div style={{ display: 'flex', gap: 6, flexWrap: 'wrap' }}>
              {onWithdrawApproval && (
                <button
                  type="button"
                  className="btn-secondary"
                  disabled={withdrawBusy}
                  style={{ fontSize: 11, padding: '4px 10px', color: '#be123c', borderColor: '#fda4af' }}
                  onClick={() => onWithdrawApproval(approval)}
                >
                  {withdrawBusy ? 'Withdrawing…' : 'Withdraw Refund Request'}
                </button>
              )}
              {onSwitchToStaff && (
                <button type="button" className="btn-secondary" style={{ fontSize: 11, padding: '4px 10px' }} onClick={onSwitchToStaff}>
                  Open Ops Staff Queue →
                </button>
              )}
            </div>
          </div>
        ) : (
          <div className="breakdown-actions" style={{ flexWrap: 'wrap' }}>
            <span className="mono" style={{ fontSize: 10.5, color: '#64748b', marginRight: 'auto' }}>
              {statusInfo ? statusInfo.label : 'Pending'} · {approval.approval_id}
            </span>
            {onWithdrawApproval && (
              <button
                type="button"
                className="btn-secondary"
                disabled={withdrawBusy}
                style={{ fontSize: 11.5, color: '#be123c', borderColor: '#fda4af' }}
                onClick={() => onWithdrawApproval(approval)}
              >
                {withdrawBusy ? 'Withdrawing…' : 'Withdraw Request'}
              </button>
            )}
            <button
              type="button"
              className="btn-primary"
              disabled={withdrawBusy}
              style={{ width: 'auto' }}
              onClick={() => onOpenApproval(approval)}
            >
              {aprStatus === 'pending_reconciliation' || aprStatus === 'failed'
                ? `Retry / Reconcile (${f.final_refund})`
                : `Review & Approve Refund (${f.final_refund})`}
            </button>
          </div>
        )
      )}
    </div>
  );
}
