import React from 'react';

export function Header({
  health,
  chaosMode,
  onToggleChaos,
  onShowPolicies,
  roleView,
  onChangeRoleView,
  pendingCount,
}) {
  return (
    <header className="topbar">
      <div className="brand">
        <div className="brand-logo">OL</div>
        <div>
          <h1 className="brand-title">OpsLedger</h1>
          <p className="brand-sub">
            {roleView === 'customer'
              ? 'Customer Support Portal (Demo View — No Auth)'
              : 'AI E-Commerce Support & Refund Workbench'}
          </p>
        </div>
      </div>

      <div className="topbar-controls">
        <div
          className="role-switcher"
          role="group"
          aria-label="Demo role view switcher"
          title="Demo UX toggle (no login required). Production enforces server-side SSO + RBAC on /api/approvals/decide."
        >
          <button
            type="button"
            className={`role-btn ${roleView === 'customer' ? 'active' : ''}`}
            onClick={() => onChangeRoleView('customer')}
          >
            Customer View
          </button>
          <button
            type="button"
            className={`role-btn ${roleView === 'staff' ? 'active' : ''}`}
            onClick={() => onChangeRoleView('staff')}
          >
            Ops Staff View
            {pendingCount > 0 && <span className="queue-badge">{pendingCount}</span>}
          </button>
        </div>

        {roleView === 'staff' && health && (
          <span className="mode-pill" title={`Model: ${health.model} · Rules: ${health.policy_rules_version}`}>
            <span className="mode-dot" style={{ background: health.llm_mode === 'gemini' ? '#4338ca' : '#047857' }} />
            {health.llm_mode === 'gemini' ? `Gemini (${health.model})` : 'Deterministic Local Mode'}
          </span>
        )}
        <button type="button" className="btn-secondary" onClick={onShowPolicies}>
          Policies (10)
        </button>
        {roleView === 'staff' && (
          <button
            type="button"
            className={`chaos-toggle ${chaosMode ? 'active' : ''}`}
            onClick={onToggleChaos}
            aria-pressed={chaosMode}
            title="Simulate temporary 503 (ORD-CHAOS-503) and partial failure (ORD-CHAOS-PARTIAL)"
          >
            <span>Chaos Mode: {chaosMode ? 'ON' : 'OFF'}</span>
            <span className="toggle-track">
              <span className="toggle-thumb" />
            </span>
          </button>
        )}
      </div>
    </header>
  );
}
