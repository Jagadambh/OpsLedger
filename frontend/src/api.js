const API_BASE = import.meta.env.VITE_API_BASE || '';

async function request(path, options = {}) {
  const res = await fetch(`${API_BASE}${path}`, {
    credentials: 'include', // Send & receive HttpOnly anonymous session cookie
    headers: { 'Content-Type': 'application/json', ...(options.headers || {}) },
    ...options,
  });
  const text = await res.text();
  let data;
  try {
    data = text ? JSON.parse(text) : {};
  } catch {
    data = { detail: text || 'Unexpected response' };
  }
  if (!res.ok) {
    throw new Error(data.detail || `Request failed (${res.status})`);
  }
  return data;
}

export const api = {
  health: () => request('/api/health'),
  getSession: () => request('/api/session'),
  resetSession: () =>
    request('/api/session/reset', {
      method: 'POST',
      body: JSON.stringify({ confirm: true }),
    }),
  sendChat: (message, conversationId, chaosMode) =>
    request('/api/chat', {
      method: 'POST',
      body: JSON.stringify({
        message,
        conversation_id: conversationId || null,
        chaos_mode: Boolean(chaosMode),
      }),
    }),
  decideApproval: ({ approvalId, decision, chaosMode, simulateRetryRecovery, expectedRefundPaise }) =>
    request('/api/approvals/decide', {
      method: 'POST',
      body: JSON.stringify({
        approval_id: approvalId,
        decision,
        chaos_mode: Boolean(chaosMode),
        simulate_retry_recovery: simulateRetryRecovery !== false,
        expected_refund_paise: expectedRefundPaise ?? null,
      }),
    }),
  withdrawApproval: ({ approvalId, conversationId, orderId, reason }) =>
    request('/api/approvals/withdraw', {
      method: 'POST',
      body: JSON.stringify({
        approval_id: approvalId || null,
        conversation_id: conversationId || null,
        order_id: orderId || null,
        reason: reason || 'Withdrawn by customer via UI',
      }),
    }),
  getOrders: () => request('/api/orders'),
  getRefunds: () => request('/api/refunds'),
  getOperations: () => request('/api/operations'),
  getEscalations: () => request('/api/escalations'),
  getPendingApprovals: () => request('/api/approvals/pending'),
  getConversations: () => request('/api/conversations'),
  getConversation: (id) => request(`/api/conversations/${encodeURIComponent(id)}`),
  getPolicies: () => request('/api/policies'),
  getPolicySection: (citation) =>
    request(`/api/policies/section?citation=${encodeURIComponent(citation)}`),
  getMetrics: () => request('/api/metrics'),
  getLatestEvals: () => request('/api/evals/latest'),
};
