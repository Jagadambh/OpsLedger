import React from 'react';

export function Header({
  health,
  sessionInfo,
  lastProvider,
  chaosMode,
  onToggleChaos,
  onShowPolicies,
  onResetSession,
  roleView,
  onChangeRoleView,
  pendingCount,
}) {
  // Show ACTUAL verified provider used on the last turn — never claim Gemini active just because a key exists!
  const effectiveProviderLabel =
    lastProvider === 'gemini'
      ? `Gemini Verified (${health?.model || 'gemini'})`
      : health?.gemini_configured
        ? 'Deterministic (Gemini fallback/unverified)'
        : 'Deterministic Local Mode';

  const dotColor = lastProvider === 'gemini' ? '#4338ca' : health?.gemini_configured ? '#b45309' : '#047857';

  return (
    <header className="topbar">
      <div className="brand">
        <div className="brand-logo">OL</div>
        <div>
          <h1 className="brand-title">OpsLedger</h1>
          <p className="brand-sub">
            {roleView === 'customer'
              ? 'Customer Portal (Demo View — No Auth)'
              : 'AI E-Commerce Support & Refund Workbench'}
            {sessionInfo ? ` · ${sessionInfo.session_label}` : ''}
          </p>
        </div>
      </div>

      <div className="topbar-controls">
        <div
          className="role-switcher"
          role="group"
          aria-label="Demo role view switcher"
          title="Demo UX toggle only (zero login). Not production authentication or RBAC."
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

        {roleView === 'staff' && (
          <span
            className="mode-pill"
            title="Reflects verified runtime provider of the latest request (never assumes active from env key alone)."
          >
            <span className="mode-dot" style={{ background: dotColor }} />
            {effectiveProviderLabel}
          </span>
        )}
        <button type="button" className="btn-secondary" onClick={onShowPolicies}>
          Policies (10)
        </button>
        {roleView === 'staff' && (
          <>
            <button
              type="button"
              className="btn-secondary"
              onClick={onResetSession}
              title="Reset ONLY your isolated anonymous demo session back to 31 seeded orders."
            >
              Reset Session
            </button>
            <button
              type="button"
              className={`chaos-toggle ${chaosMode ? 'active' : ''}`}
              onClick={onToggleChaos}
              aria-pressed={chaosMode}
              title="Simulate temporary 503 (ORD-CHAOS-503) and partial failure (ORD-CHAOS-PARTIAL)"
            >
              <span>Chaos: {chaosMode ? 'ON' : 'OFF'}</span>
              <span className="toggle-track">
                <span className="toggle-thumb" />
              </span>
            </button>
          </>
        )}
      </div>
    </header>
  );
}
