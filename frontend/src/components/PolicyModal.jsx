import React from 'react';

export function PolicyModal({ policies, activeSection, onSelectSection, onClose }) {
  return (
    <div className="modal-backdrop" role="dialog" aria-modal="true">
      <div className="modal-box" style={{ maxWidth: 680 }}>
        <div className="modal-head">
          <h3>
            {activeSection
              ? `[${activeSection.citation}] ${activeSection.section_title}`
              : 'Operational Policy Knowledge Base (10 Documents)'}
          </h3>
          <button type="button" className="btn-secondary" onClick={onClose}>
            Close
          </button>
        </div>
        <div className="modal-body">
          {activeSection ? (
            <div>
              <div style={{ display: 'flex', flexWrap: 'wrap', gap: 6, marginBottom: 10 }}>
                <span className="badge badge-neutral">{activeSection.title}</span>
                <span className="badge badge-neutral">v{activeSection.version}</span>
                <span className="badge badge-neutral">Effective {activeSection.effective_date}</span>
                <span className="badge badge-full">Precedence {activeSection.precedence}</span>
              </div>
              {activeSection.supersedes && activeSection.supersedes.length > 0 && (
                <div className="alert alert-warning" style={{ marginTop: 0, marginBottom: 10 }}>
                  Supersedes: {activeSection.supersedes.join(', ')}
                </div>
              )}
              <div style={{ whiteSpace: 'pre-wrap', fontSize: 13, lineHeight: 1.6, color: '#1e293b' }}>
                {activeSection.content}
              </div>
              {onSelectSection && (
                <div style={{ marginTop: 14 }}>
                  <button type="button" className="btn-secondary" onClick={() => onSelectSection(null)}>
                    ← Back to all 10 policies
                  </button>
                </div>
              )}
            </div>
          ) : (
            <div className="table-wrap">
              <table className="data-table">
                <thead>
                  <tr>
                    <th>Doc ID</th>
                    <th>Title</th>
                    <th>Ver / Date</th>
                    <th>Priority</th>
                    <th>Supersedes</th>
                  </tr>
                </thead>
                <tbody>
                  {(policies || []).map((d) => (
                    <tr key={d.doc_id}>
                      <td className="mono" style={{ fontWeight: 700, whiteSpace: 'nowrap' }}>{d.doc_id}</td>
                      <td>
                        <div style={{ fontWeight: 600 }}>{d.title}</div>
                        <div style={{ fontSize: 10.5, color: '#64748b' }}>
                          {d.category} · {d.section_count} sections
                        </div>
                      </td>
                      <td className="mono" style={{ fontSize: 11, whiteSpace: 'nowrap' }}>
                        v{d.version}<br />{d.effective_date}
                      </td>
                      <td className="mono" style={{ fontWeight: 600 }}>{d.precedence}</td>
                      <td className="mono" style={{ fontSize: 10.5, color: '#b45309' }}>
                        {d.supersedes.length ? d.supersedes.join(', ') : '—'}
                      </td>
                    </tr>
                  ))}
                </tbody>
              </table>
            </div>
          )}
        </div>
      </div>
    </div>
  );
}
