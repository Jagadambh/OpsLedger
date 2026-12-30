import React, { useCallback, useEffect, useState } from 'react';
import { api } from './api.js';
import { Header } from './components/Header.jsx';
import { MetricsBar } from './components/MetricsBar.jsx';
import { PresetBar } from './components/PresetBar.jsx';
import { ChatPanel } from './components/ChatPanel.jsx';
import { ApprovalModal } from './components/ApprovalModal.jsx';
import { DataTables } from './components/DataTables.jsx';
import { TracePanel } from './components/TracePanel.jsx';
import { PolicyModal } from './components/PolicyModal.jsx';

export default function App() {
  const [health, setHealth] = useState(null);
  const [sessionInfo, setSessionInfo] = useState(null);
  const [lastProvider, setLastProvider] = useState('deterministic');
  const [roleView, setRoleView] = useState('staff');
  const [chaosMode, setChaosMode] = useState(false);
  const [conversations, setConversations] = useState([]);
  const [conversationId, setConversationId] = useState(null);
  const [messages, setMessages] = useState([]);
  const [input, setInput] = useState('');
  const [loading, setLoading] = useState(false);
  const [error, setError] = useState(null);

  const [orders, setOrders] = useState([]);
  const [refunds, setRefunds] = useState([]);
  const [operations, setOperations] = useState([]);
  const [escalations, setEscalations] = useState([]);
  const [pendingApprovals, setPendingApprovals] = useState([]);
  const [metrics, setMetrics] = useState(null);
  const [evalSummary, setEvalSummary] = useState(null);
  const [policies, setPolicies] = useState([]);

  const [activeTab, setActiveTab] = useState('data');
  const [lastTrace, setLastTrace] = useState(null);
  const [modalApproval, setModalApproval] = useState(null);
  const [approvalBusy, setApprovalBusy] = useState(false);
  const [withdrawBusy, setWithdrawBusy] = useState(false);

  const [showPoliciesModal, setShowPoliciesModal] = useState(false);
  const [activePolicySection, setActivePolicySection] = useState(null);

  const refreshData = useCallback(async () => {
    try {
      const [ord, ref, ops, esc, pend, met, convs] = await Promise.all([
        api.getOrders(),
        api.getRefunds(),
        api.getOperations(),
        api.getEscalations(),
        api.getPendingApprovals(),
        api.getMetrics(),
        api.getConversations(),
      ]);
      setOrders(ord.orders || []);
      setRefunds(ref.refunds || []);
      setOperations(ops.operations || []);
      setEscalations(esc.escalations || []);
      setPendingApprovals(pend.approvals || []);
      setMetrics(met);
      setConversations(convs.conversations || []);
    } catch (err) {
      setError(`Failed to refresh dashboard data: ${err.message}`);
    }
  }, []);

  useEffect(() => {
    (async () => {
      try {
        // Initialize session cookie FIRST so all parallel reads share the exact same anonymous session!
        const sess = await api.getSession();
        setSessionInfo(sess);
        const [h, p, ev] = await Promise.all([api.health(), api.getPolicies(), api.getLatestEvals()]);
        setHealth(h);
        setPolicies(p.documents || []);
        setEvalSummary(ev);
      } catch (err) {
        setError(`Backend connection failed: ${err.message}`);
      }
      await refreshData();
    })();
  }, [refreshData]);

  const startNewTicket = () => {
    setConversationId(null);
    setMessages([]);
    setLastTrace(null);
    setModalApproval(null);
    setError(null);
  };

  const openConversation = async (id) => {
    try {
      const conv = await api.getConversation(id);
      setConversationId(conv.conversation_id);
      setMessages(conv.messages || []);
      setLastTrace(conv.last_trace || null);
      if (conv.last_trace?.provider) setLastProvider(conv.last_trace.provider);
      setError(null);
    } catch (err) {
      setError(err.message);
    }
  };

  const syncConversationMessages = async (cid) => {
    if (!cid) return;
    try {
      const conv = await api.getConversation(cid);
      setMessages(conv.messages || []);
      if (conv.last_trace) setLastTrace(conv.last_trace);
    } catch {
      // Ignore silent refresh errors
    }
  };

  const sendMessage = async (text, forceChaosOverride) => {
    if (loading) return;
    const useChaos = typeof forceChaosOverride === 'boolean' ? forceChaosOverride : chaosMode;
    setError(null);
    setInput('');
    setMessages((prev) => [...prev, { role: 'user', content: text }]);
    setLoading(true);
    try {
      const res = await api.sendChat(text, conversationId, useChaos);
      setConversationId(res.conversation_id);
      setLastTrace(res.trace || null);
      setLastProvider(res.provider || 'deterministic');
      // Reload synced messages from server so invalidated approvals update immediately!
      await syncConversationMessages(res.conversation_id);
      await refreshData();
    } catch (err) {
      setError(err.message);
    } finally {
      setLoading(false);
    }
  };

  const handleRunPreset = (prompt, enableChaos) => {
    if (loading) return;
    if (enableChaos) setChaosMode(true);
    setConversationId(null);
    setLastTrace(null);
    setModalApproval(null);
    setError(null);
    setMessages([{ role: 'user', content: prompt }]);
    setLoading(true);
    api
      .sendChat(prompt, null, enableChaos || chaosMode)
      .then(async (res) => {
        setConversationId(res.conversation_id);
        setLastTrace(res.trace || null);
        setLastProvider(res.provider || 'deterministic');
        await syncConversationMessages(res.conversation_id);
        await refreshData();
      })
      .catch((err) => setError(err.message))
      .finally(() => setLoading(false));
  };

  const handleApprovalDecision = async (decision, simulateRecovery) => {
    if (!modalApproval || approvalBusy) return;
    setApprovalBusy(true);
    setError(null);
    const targetConvId = modalApproval.conversation_id || conversationId;
    try {
      await api.decideApproval({
        approvalId: modalApproval.approval_id,
        decision,
        chaosMode,
        simulateRetryRecovery: simulateRecovery,
        expectedRefundPaise: modalApproval.expected_refund_paise,
      });
      setModalApproval(null);
      if (targetConvId) {
        await syncConversationMessages(targetConvId);
        if (!conversationId) setConversationId(targetConvId);
      }
      await refreshData();
    } catch (err) {
      setError(`Approval action failed: ${err.message}`);
      setModalApproval(null);
      if (targetConvId) await syncConversationMessages(targetConvId);
      await refreshData();
    } finally {
      setApprovalBusy(false);
    }
  };

  const handleWithdrawApproval = async (apr) => {
    if (!apr || withdrawBusy || approvalBusy) return;
    setWithdrawBusy(true);
    setError(null);
    const targetConvId = apr.conversation_id || conversationId;
    try {
      await api.withdrawApproval({
        approvalId: apr.approval_id,
        conversationId: targetConvId,
        orderId: apr.order_id,
        reason: 'Withdrawn via Withdraw Refund Request button',
      });
      if (modalApproval?.approval_id === apr.approval_id) {
        setModalApproval(null);
      }
      if (targetConvId) {
        await syncConversationMessages(targetConvId);
      }
      await refreshData();
    } catch (err) {
      setError(`Withdrawal failed: ${err.message}`);
      if (targetConvId) await syncConversationMessages(targetConvId);
      await refreshData();
    } finally {
      setWithdrawBusy(false);
    }
  };

  const handleResetSession = async () => {
    const confirmed = window.confirm(
      'Reset ONLY your isolated demo session back to the 31 fresh seeded orders? Other visitors are completely unaffected.'
    );
    if (!confirmed) return;
    try {
      await api.resetSession();
      startNewTicket();
      setLastProvider('deterministic');
      await refreshData();
    } catch (err) {
      setError(`Session reset failed: ${err.message}`);
    }
  };

  const handleCiteClick = async (citation) => {
    try {
      const section = await api.getPolicySection(citation);
      setActivePolicySection(section);
      setShowPoliciesModal(true);
    } catch (err) {
      setError(`Could not load policy section ${citation}: ${err.message}`);
    }
  };

  return (
    <div className="app-shell">
      <Header
        health={health}
        sessionInfo={sessionInfo}
        lastProvider={lastProvider}
        chaosMode={chaosMode}
        onToggleChaos={() => setChaosMode((v) => !v)}
        onShowPolicies={() => {
          setActivePolicySection(null);
          setShowPoliciesModal(true);
        }}
        onResetSession={handleResetSession}
        roleView={roleView}
        onChangeRoleView={(next) => {
          setRoleView(next);
          if (next === 'staff' && pendingApprovals.length > 0) {
            setActiveTab('queue');
          }
        }}
        pendingCount={pendingApprovals.length}
      />
      {roleView === 'staff' && <MetricsBar metrics={metrics} evalSummary={evalSummary} />}

      {error && (
        <div className="alert alert-danger" style={{ margin: '8px 16px 0', display: 'flex', justifyContent: 'space-between', alignItems: 'center' }}>
          <span>{error}</span>
          <button type="button" className="btn-secondary" style={{ padding: '2px 8px', fontSize: 11 }} onClick={() => setError(null)}>
            Dismiss
          </button>
        </div>
      )}

      <div className={`workspace ${roleView === 'customer' ? 'customer-mode' : ''}`}>
        {/* Left Sidebar */}
        <aside className="sidebar">
          <div className="sidebar-head">
            <button type="button" className="btn-primary" onClick={startNewTicket}>
              + New Support Ticket
            </button>
          </div>
          <div className="sidebar-section-label">Your Conversations</div>
          <div className="conv-list">
            {conversations.length === 0 ? (
              <div style={{ fontSize: 11.5, color: '#64748b', padding: 8 }}>
                No tickets yet in this session.
              </div>
            ) : (
              conversations.map((c) => (
                <button
                  key={c.conversation_id}
                  type="button"
                  className={`conv-item ${c.conversation_id === conversationId ? 'active' : ''}`}
                  onClick={() => openConversation(c.conversation_id)}
                >
                  <div className="conv-title">{c.title}</div>
                  <div className="conv-meta">
                    <span className="mono">{c.active_order_id || 'Policy'}</span>
                    <span>· {c.message_count} msgs</span>
                  </div>
                </button>
              ))
            )}
          </div>
          <div className="sidebar-footer">
            {roleView === 'staff' ? (
              <>
                <strong>Chaos Test Order IDs</strong>
                <div className="chaos-id-box">
                  ORD-CHAOS-503 → Temp 503<br />
                  ORD-CHAOS-PARTIAL → Cancel + Timeout
                </div>
              </>
            ) : (
              <div style={{ fontSize: 11, lineHeight: 1.45 }}>
                <strong>Customer Demo View</strong><br />
                No login required. Requests go to your session&apos;s Ops Staff Queue. Switch views to review (demo toggle, not RBAC).
              </div>
            )}
          </div>
        </aside>

        {/* Center Multi-Turn Chat */}
        <main className="chat-column">
          <PresetBar onRunPreset={handleRunPreset} disabled={loading} />
          <ChatPanel
            messages={messages}
            loading={loading}
            input={input}
            onInputChange={setInput}
            onSend={sendMessage}
            onOpenApproval={(apr) => setModalApproval(apr)}
            onWithdrawApproval={handleWithdrawApproval}
            withdrawBusy={withdrawBusy}
            onCiteClick={handleCiteClick}
            roleView={roleView}
            onSwitchToStaff={() => {
              setRoleView('staff');
              setActiveTab('queue');
            }}
          />
        </main>

        {/* Right Read-Only DB, Queue & Execution Trace Inspector (Ops Staff View) */}
        {roleView === 'staff' && (
          <section className="inspector">
            <div className="tabs">
              <button
                type="button"
                className={`tab-btn ${activeTab === 'queue' ? 'active' : ''}`}
                onClick={() => setActiveTab('queue')}
              >
                Queue ({pendingApprovals.length})
              </button>
              <button
                type="button"
                className={`tab-btn ${activeTab === 'data' ? 'active' : ''}`}
                onClick={() => setActiveTab('data')}
              >
                Orders &amp; Refunds
              </button>
              <button
                type="button"
                className={`tab-btn ${activeTab === 'trace' ? 'active' : ''}`}
                onClick={() => setActiveTab('trace')}
              >
                Trace
              </button>
              <button
                type="button"
                className={`tab-btn ${activeTab === 'evals' ? 'active' : ''}`}
                onClick={() => setActiveTab('evals')}
              >
                Evals
              </button>
            </div>

            <div className="tab-body">
              {activeTab === 'queue' && (
                <div>
                  <div className="alert alert-info" style={{ marginTop: 0, marginBottom: 10 }}>
                    Isolated queue for <strong>{sessionInfo?.session_label || 'your session'}</strong>.
                    Other visitors cannot view, approve, or reset your records.
                  </div>
                  {pendingApprovals.length === 0 ? (
                    <div style={{ color: '#64748b', fontSize: 12.5, padding: 12 }}>
                      No pending approvals in your queue. Read-only status checks do not create approvals.
                    </div>
                  ) : (
                    pendingApprovals.map((apr) => (
                      <div key={apr.approval_id} className="trace-card">
                        <h4>
                          <span className="mono">{apr.order_id} · {apr.breakdown?.product_name}</span>
                          <span className={`badge ${apr.breakdown?.refund_type === 'full' ? 'badge-full' : 'badge-partial'}`}>
                            {apr.expected_refund_formatted}
                          </span>
                        </h4>
                        <div style={{ fontSize: 11.5, color: '#475569', marginBottom: 8 }}>
                          Approval: <code className="mono">{apr.approval_id}</code> ·{' '}
                          Status: <strong>{apr.status}</strong><br />
                          Operation: <code>{apr.operation}</code> · Deductions:{' '}
                          <span className="mono">{apr.breakdown?.formatted_amounts?.total_deductions}</span>
                        </div>
                        <div style={{ display: 'flex', justifyContent: 'flex-end', gap: 8, flexWrap: 'wrap' }}>
                          <button
                            type="button"
                            className="btn-secondary"
                            style={{ fontSize: 11.5 }}
                            onClick={() => openConversation(apr.conversation_id)}
                          >
                            Open Ticket
                          </button>
                          <button
                            type="button"
                            className="btn-secondary"
                            disabled={withdrawBusy}
                            style={{ fontSize: 11.5, color: '#be123c', borderColor: '#fda4af' }}
                            onClick={() => handleWithdrawApproval(apr)}
                          >
                            {withdrawBusy ? 'Withdrawing…' : 'Withdraw'}
                          </button>
                          <button
                            type="button"
                            className="btn-primary"
                            disabled={withdrawBusy}
                            style={{ width: 'auto', fontSize: 11.5 }}
                            onClick={() => setModalApproval(apr)}
                          >
                            {apr.status === 'pending_reconciliation' || apr.status === 'failed'
                              ? 'Reconcile / Retry'
                              : 'Review & Decide'}
                          </button>
                        </div>
                      </div>
                    ))
                  )}
                </div>
              )}
              {activeTab === 'data' && (
                <DataTables
                  orders={orders}
                  refunds={refunds}
                  operations={operations}
                  escalations={escalations}
                />
              )}
              {activeTab === 'trace' && (
                <TracePanel trace={lastTrace} onCiteClick={handleCiteClick} />
              )}
              {activeTab === 'evals' && (
                <div>
                  {!evalSummary || !evalSummary.available ? (
                    <div className="alert alert-info">
                      Run <code>python -m backend.evals.runner</code> to generate live evaluation results.
                    </div>
                  ) : (
                    <>
                      <div className="trace-card">
                        <h4>
                          <span>Evaluation Summary ({evalSummary.report.mode})</span>
                          <span className="badge badge-full">
                            {evalSummary.report.total_passed}/{evalSummary.report.total_cases} ({evalSummary.report.overall_pass_rate_pct}%)
                          </span>
                        </h4>
                        <div style={{ fontSize: 11.5, color: '#475569' }}>
                          Mandatory (15 core): <strong>{evalSummary.report.mandatory_passed}/{evalSummary.report.mandatory_cases} ({evalSummary.report.mandatory_pass_rate_pct}%)</strong>
                          <br />
                          Reference Date: <code>{evalSummary.report.reference_date}</code>
                        </div>
                      </div>
                      <div className="table-wrap">
                        <table className="data-table">
                          <thead>
                            <tr>
                              <th>Group</th>
                              <th>Core</th>
                              <th>Full</th>
                              <th>Rate</th>
                            </tr>
                          </thead>
                          <tbody>
                            {Object.entries(evalSummary.report.groups || {}).map(([grp, st]) => (
                              <tr key={grp}>
                                <td style={{ fontWeight: 600 }}>{grp}</td>
                                <td className="mono">{st.mandatory_passed}/{st.mandatory_total}</td>
                                <td className="mono">{st.passed}/{st.total}</td>
                                <td className="mono" style={{ fontWeight: 700, color: st.pass_rate_pct === 100 ? '#047857' : '#b45309' }}>
                                  {st.pass_rate_pct}%
                                </td>
                              </tr>
                            ))}
                          </tbody>
                        </table>
                      </div>
                    </>
                  )}
                </div>
              )}
            </div>
          </section>
        )}
      </div>

      <ApprovalModal
        approval={modalApproval}
        chaosMode={chaosMode}
        busy={approvalBusy}
        onClose={() => setModalApproval(null)}
        onConfirm={handleApprovalDecision}
      />

      {showPoliciesModal && (
        <PolicyModal
          policies={policies}
          activeSection={activePolicySection}
          onSelectSection={setActivePolicySection}
          onClose={() => setShowPoliciesModal(false)}
        />
      )}
    </div>
  );
}
