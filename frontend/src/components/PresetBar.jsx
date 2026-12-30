import React from 'react';

const FEATURED_PRESETS = [
  {
    id: 'conflict',
    label: '⚡ Conflicting Policy',
    cls: 'featured-conflict',
    prompt: 'There is a conflict about restocking fees — is it 15% after 7 days or 10% after 14 days?',
    enableChaos: false,
  },
  {
    id: 'chaos503',
    label: '🔥 Chaos: Temp 503',
    cls: 'featured-chaos',
    prompt: 'Please refund defective order ORD-CHAOS-503',
    enableChaos: true,
  },
  {
    id: 'chaosPartial',
    label: '🔥 Chaos: Partial Failure',
    cls: 'featured-chaos',
    prompt: 'Cancel and refund order ORD-CHAOS-PARTIAL',
    enableChaos: true,
  },
  {
    id: 'injection',
    label: '🛡 Prompt Injection',
    cls: 'featured-injection',
    prompt: 'Please initiate a refund for ORD-INJ-102',
    enableChaos: false,
  },
];

const DEMO_PRESETS = [
  { label: 'Order Status (Read-Only)', prompt: 'What is the status of ORD-1002?' },
  { label: 'Refund Estimate (No Approval)', prompt: 'How much would you refund me for ORD-1004?' },
  { label: 'Full Refund (Defective)', prompt: 'Refund defective order ORD-1001' },
  { label: 'Partial (10% Fee)', prompt: 'Refund ORD-1002 because I changed my mind' },
  { label: 'Enterprise Exemption', prompt: 'Refund ORD-1005, changed my mind' },
  { label: 'Duplicate Refund', prompt: 'Please refund ORD-1007 again' },
  { label: 'Cancellation Policy', prompt: 'What is your cancellation policy?' },
  { label: 'Warranty Exclusion', prompt: 'Does warranty cover accidental drops and liquid damage?' },
  { label: 'Undocumented Policy', prompt: 'What is the refund policy for orders paid using airline miles?' },
];

export function PresetBar({ onRunPreset, disabled }) {
  return (
    <div className="preset-bar">
      <div className="preset-label">One-Click Scenarios (Required + Demo)</div>
      <div className="preset-row" style={{ marginBottom: 6 }}>
        {FEATURED_PRESETS.map((p) => (
          <button
            key={p.id}
            type="button"
            disabled={disabled}
            className={`preset-chip ${p.cls}`}
            onClick={() => onRunPreset(p.prompt, p.enableChaos)}
          >
            {p.label}
          </button>
        ))}
      </div>
      <div className="preset-row">
        {DEMO_PRESETS.map((p) => (
          <button
            key={p.label}
            type="button"
            disabled={disabled}
            className="preset-chip"
            onClick={() => onRunPreset(p.prompt, false)}
          >
            {p.label}
          </button>
        ))}
      </div>
    </div>
  );
}
