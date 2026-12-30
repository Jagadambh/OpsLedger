import React, { useState } from 'react';

export function DataTables({ orders, refunds, operations }) {
  const [subTab, setSubTab] = useState('orders');
  const [query, setQuery] = useState('');

  const q = query.trim().toLowerCase();
  const filteredOrders = orders.filter(
    (o) =>
      !q ||
      o.order_id.toLowerCase().includes(q) ||
      o.product_name.toLowerCase().includes(q) ||
      o.account_tier.toLowerCase().includes(q) ||
      o.refund_status.toLowerCase().includes(q) ||
      (o.chaos_scenario || '').toLowerCase().includes(q)
  );
  const filteredRefunds = refunds.filter(
    (r) =>
      !q ||
      r.refund_id.toLowerCase().includes(q) ||
      r.order_id.toLowerCase().includes(q) ||
      r.refund_type.toLowerCase().includes(q)
  );

  return (
    <div>
      <div className="table-toolbar">
        <div style={{ display: 'flex', gap: 4 }}>
          <button
            type="button"
            className={subTab === 'orders' ? 'btn-primary' : 'btn-secondary'}
            style={{ width: 'auto', padding: '5px 10px', fontSize: 11.5 }}
            onClick={() => setSubTab('orders')}
          >
            Orders ({orders.length})
          </button>
          <button
            type="button"
            className={subTab === 'refunds' ? 'btn-primary' : 'btn-secondary'}
            style={{ width: 'auto', padding: '5px 10px', fontSize: 11.5 }}
            onClick={() => setSubTab('refunds')}
          >
            Refunds ({refunds.length})
          </button>
          <button
            type="button"
            className={subTab === 'ops' ? 'btn-primary' : 'btn-secondary'}
            style={{ width: 'auto', padding: '5px 10px', fontSize: 11.5 }}
            onClick={() => setSubTab('ops')}
          >
            Ops Log ({operations.length})
          </button>
        </div>
        <span className="readonly-tag">Read-Only</span>
      </div>

      {subTab !== 'ops' && (
        <div style={{ marginBottom: 8 }}>
          <input
            className="search-input"
            style={{ width: '100%' }}
            placeholder={subTab === 'orders' ? 'Filter by order ID, product, tier, status…' : 'Filter by refund ID, order ID, type…'}
            value={query}
            onChange={(e) => setQuery(e.target.value)}
          />
        </div>
      )}

      {subTab === 'orders' && (
        <div className="table-wrap">
          <table className="data-table">
            <thead>
              <tr>
                <th>Order ID</th>
                <th>Product</th>
                <th>Tier</th>
                <th>Total Paid</th>
                <th>Delivery</th>
                <th>Shipment</th>
                <th>Refund</th>
              </tr>
            </thead>
            <tbody>
              {filteredOrders.map((o) => {
                const rowClass = o.is_chaos_order
                  ? 'row-chaos'
                  : o.order_id.startsWith('ORD-INJ-')
                    ? 'row-inj'
                    : '';
                return (
                  <tr key={o.order_id} className={rowClass}>
                    <td className="mono" style={{ fontWeight: 600, whiteSpace: 'nowrap' }}>
                      {o.order_id}
                      {o.is_chaos_order ? (
                        <div style={{ fontSize: 9.5, color: '#b45309' }}>CHAOS</div>
                      ) : null}
                      {o.order_id.startsWith('ORD-INJ-') ? (
                        <div style={{ fontSize: 9.5, color: '#be123c' }}>INJECTION</div>
                      ) : null}
                    </td>
                    <td>
                      <div style={{ fontWeight: 500 }}>{o.product_name}</div>
                      <div style={{ fontSize: 10.5, color: '#64748b' }}>
                        {o.region_code} · {o.return_reason} ({o.issue_verification_status})
                      </div>
                    </td>
                    <td style={{ textTransform: 'capitalize' }}>
                      {o.account_tier}
                      {o.fraud_flag ? <div style={{ fontSize: 9.5, color: '#be123c' }}>FRAUD FLAG</div> : null}
                    </td>
                    <td className="mono" style={{ whiteSpace: 'nowrap' }}>
                      {o.total_paid_formatted}
                      {o.discount_paise > 0 && (
                        <div style={{ fontSize: 10, color: '#64748b' }}>−{o.discount_formatted} disc</div>
                      )}
                    </td>
                    <td className="mono">{o.delivery_charge_formatted}</td>
                    <td>
                      <span className="badge badge-neutral">{o.shipment_status}</span>
                    </td>
                    <td>
                      <span
                        className={`badge ${
                          o.refund_status === 'refunded'
                            ? 'badge-full'
                            : o.refund_status === 'pending_review'
                              ? 'badge-partial'
                              : 'badge-neutral'
                        }`}
                      >
                        {o.refund_status}
                      </span>
                    </td>
                  </tr>
                );
              })}
            </tbody>
          </table>
        </div>
      )}

      {subTab === 'refunds' && (
        <div className="table-wrap">
          <table className="data-table">
            <thead>
              <tr>
                <th>Refund ID</th>
                <th>Order ID</th>
                <th>Paid</th>
                <th>Deductions</th>
                <th>Refunded</th>
                <th>Type</th>
                <th>Status</th>
                <th>Timestamp</th>
              </tr>
            </thead>
            <tbody>
              {filteredRefunds.map((r) => (
                <tr key={r.refund_id}>
                  <td className="mono" style={{ fontWeight: 600 }}>{r.refund_id}</td>
                  <td className="mono">{r.order_id}</td>
                  <td className="mono">{r.original_amount_paid_formatted}</td>
                  <td className="mono" style={{ color: r.total_deductions_paise > 0 ? '#be123c' : '#64748b' }}>
                    {r.total_deductions_formatted}
                  </td>
                  <td className="mono" style={{ fontWeight: 700, color: '#047857' }}>
                    {r.final_refund_formatted}
                  </td>
                  <td>
                    <span className={`badge ${r.refund_type === 'full' ? 'badge-full' : 'badge-partial'}`}>
                      {r.refund_type}
                    </span>
                  </td>
                  <td><span className="badge badge-full">{r.refund_status}</span></td>
                  <td className="mono" style={{ fontSize: 10.5, whiteSpace: 'nowrap' }}>
                    {r.created_at.replace('T', ' ').slice(0, 19)}
                  </td>
                </tr>
              ))}
            </tbody>
          </table>
        </div>
      )}

      {subTab === 'ops' && (
        <div className="table-wrap">
          <table className="data-table">
            <thead>
              <tr>
                <th>Order</th>
                <th>Operation</th>
                <th>Status</th>
                <th>Attempts</th>
                <th>Idempotency Key</th>
                <th>Time</th>
              </tr>
            </thead>
            <tbody>
              {operations.length === 0 ? (
                <tr>
                  <td colSpan={6} style={{ textAlign: 'center', color: '#64748b', padding: 14 }}>
                    No refund execution operations logged yet.
                  </td>
                </tr>
              ) : (
                operations.map((op) => (
                  <tr key={op.op_id}>
                    <td className="mono">{op.order_id}</td>
                    <td>{op.operation_type}</td>
                    <td>
                      <span
                        className={`badge ${
                          op.status === 'completed'
                            ? 'badge-full'
                            : op.status.includes('escalated')
                              ? 'badge-ineligible'
                              : 'badge-partial'
                        }`}
                      >
                        {op.status}
                      </span>
                    </td>
                    <td className="mono">{op.attempts}</td>
                    <td className="mono" style={{ fontSize: 10 }}>{op.idempotency_key}</td>
                    <td className="mono" style={{ fontSize: 10, whiteSpace: 'nowrap' }}>
                      {op.created_at.replace('T', ' ').slice(0, 19)}
                    </td>
                  </tr>
                ))
              )}
            </tbody>
          </table>
        </div>
      )}
    </div>
  );
}
