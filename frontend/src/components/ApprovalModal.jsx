import React, { useState } from 'react';

export function ApprovalModal({ approval, chaosMode, busy, onClose, onConfirm }) {
  const [simulateRecovery, setSimulateRecovery] = useState(true);
  if (!approval) return null;

  const elig = approval.breakdown || {};
  const f = elig.formatted_amounts || {};
  const isChaosOrder = elig.order_id === 'ORD-CHAOS-503' || elig.order_id === 'ORD-CHAOS-PARTIAL';
  const isTerminal = ['executed', 'rejected', 'cancelled', 'expired', 'invalidated'].includes(approval.status);

  return (
    <div className="modal-backdrop" role="dialog" aria-modal="true" aria-labelledby="approval-modal-title">
      <div className="modal-box">
        <div className="modal-head">
          <h3 id="approval-modal-title">Human Approval Required</h3>
          <button type="button" className="btn-secondary" onClick={onClose} disabled={busy}>
            Close
          </button>
        </div>

        <div className="modal-body">
          <div className="alert alert-info" style={{ marginTop: 0, marginBottom: 12 }}>
            This action modifies the database and executes a simulated refund transaction bound strictly
            to the order, amount, and idempotency key below.
          </div>

          <div className="money-grid" style={{ marginBottom: 10 }}>
            <span className="lbl">Approval ID</span>
            <span className="val">{approval.approval_id}</span>
            <span className="lbl">Idempotency Key</span>
            <span className="val" style={{ fontSize: 11 }}>{approval.idempotency_key}</span>
            <span className="lbl">Operation</span>
            <span className="val">{approval.operation}</span>
            <span className="lbl">Order ID / Product</span>
            <span className="val">{elig.order_id} · {elig.product_name}</span>
            <span className="sep" />
            <span className="lbl">Original Product Price</span>
            <span className="val">{f.original_product_price}</span>
            <span className="lbl">Discount Applied</span>
            <span className="val">−{f.discount_applied}</span>
            <span className="lbl">Actual Merchandise Paid</span>
            <span className="val">{f.actual_merchandise_paid}</span>
            <span className="lbl">Original Delivery Charge</span>
            <span className="val">{f.original_delivery_charge}</span>
            <span className="lbl">Total Paid</span>
            <span className="val">{f.total_paid}</span>
            <span className="sep" />
            <span className="lbl">Restocking Fee ({elig.restocking_fee_pct}%)</span>
            <span className="val ded">−{f.restocking_fee}</span>
            <span className="lbl">Non-Refundable Delivery</span>
            <span className="val ded">−{f.non_refundable_delivery}</span>
            <span className="lbl">Total Deductions</span>
            <span className="val ded">−{f.total_deductions}</span>
            <span className="sep" />
            <span className="total-lbl">Exact Approved Refund</span>
            <span className="total-val">{f.final_refund}</span>
          </div>

          {elig.applied_exemptions && elig.applied_exemptions.length > 0 && (
            <div style={{ marginBottom: 10 }}>
              <div style={{ fontSize: 11, fontWeight: 700, color: '#475569', marginBottom: 4 }}>
                APPLIED EXEMPTIONS
              </div>
              <div className="exemption-list">
                {elig.applied_exemptions.map((ex) => (
                  <span key={ex.code} className="exemption-chip">
                    ✓ {ex.label} [{ex.citation}]
                  </span>
                ))}
              </div>
            </div>
          )}

          {elig.policy_references && elig.policy_references.length > 0 && (
            <div style={{ marginBottom: 10 }}>
              <div style={{ fontSize: 11, fontWeight: 700, color: '#475569', marginBottom: 4 }}>
                POLICY CITATIONS
              </div>
              <div className="citation-row">
                {elig.policy_references.map((c) => (
                  <span key={c} className="citation-chip">[{c}]</span>
                ))}
              </div>
            </div>
          )}

          {isChaosOrder && chaosMode && (
            <div className="alert alert-warning">
              <strong>Chaos Mode Active ({elig.order_id}):</strong>
              <label style={{ display: 'flex', alignItems: 'center', gap: 8, marginTop: 6, cursor: 'pointer' }}>
                <input
                  type="checkbox"
                  checked={simulateRecovery}
                  onChange={(e) => setSimulateRecovery(e.target.checked)}
                />
                <span>
                  Allow backend recovery on retry (uncheck to simulate persistent 503 / unresolved partial failure escalation)
                </span>
              </label>
            </div>
          )}
        </div>

        <div className="modal-foot">
          <button
            type="button"
            className="btn-danger"
            disabled={busy || isTerminal}
            onClick={() => onConfirm('reject', simulateRecovery)}
          >
            Reject
          </button>
          <button
            type="button"
            className="btn-success"
            disabled={busy || isTerminal}
            onClick={() => onConfirm('approve', simulateRecovery)}
          >
            {isTerminal
              ? `Closed (${approval.status})`
              : busy
                ? 'Executing…'
                : `Approve & Execute (${f.final_refund})`}
          </button>
        </div>
      </div>
    </div>
  );
}
