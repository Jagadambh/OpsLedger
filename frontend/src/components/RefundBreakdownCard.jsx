import React from 'react';

export function RefundBreakdownCard({
  eligibility,
  approval,
  onOpenApproval,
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

  return (
    <div className="breakdown-card">
      <div className="breakdown-head">
        <div>
          <span className="breakdown-title mono">{eligibility.order_id}</span>{' '}
          <span style={{ color: '#475569', fontSize: 12 }}>— {eligibility.product_name}</span>
        </div>
        <span className={`badge ${badgeClass}`}>{badgeLabel}</span>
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

      {isEligible && approval && approval.status === 'pending' && (
        roleView === 'customer' ? (
          <div className="alert alert-info" style={{ marginTop: 10, display: 'flex', alignItems: 'center', justifyContent: 'space-between', gap: 10, flexWrap: 'wrap' }}>
            <span>
              <strong>Submitted — Pending Ops Staff Review</strong>{' '}
              <span className="mono" style={{ fontSize: 11 }}>({approval.approval_id})</span>.
              Customers cannot self-approve refunds.
            </span>
            {onSwitchToStaff && (
              <button type="button" className="btn-secondary" style={{ fontSize: 11, padding: '4px 10px' }} onClick={onSwitchToStaff}>
                Open Ops Staff Queue →
              </button>
            )}
          </div>
        ) : (
          <div className="breakdown-actions">
            <span className="mono" style={{ fontSize: 10.5, color: '#64748b', marginRight: 'auto' }}>
              Approval required · {approval.approval_id}
            </span>
            <button type="button" className="btn-primary" style={{ width: 'auto' }} onClick={() => onOpenApproval(approval)}>
              Review &amp; Approve Refund ({f.final_refund})
            </button>
          </div>
        )
      )}
    </div>
  );
}
