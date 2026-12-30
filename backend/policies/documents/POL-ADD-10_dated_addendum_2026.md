---
doc_id: POL-ADD-10
title: Dated Policy Addendum (2026-09-01)
version: "2.0"
effective_date: "2026-09-01"
category: addendum
precedence: 100
supersedes:
  - "POL-RST-09 §1.1"
  - "POL-REF-01 §2.1"
  - "POL-SHP-03 §3.1"
---

## 1.1 Precedence and Effective Date
Effective 2026-09-01, this Dated Policy Addendum holds the highest precedence (priority 100) across OpsLedger operational policies. Whenever this addendum conflicts with POL-RST-09, POL-REF-01, or POL-SHP-03, this addendum governs. It partially replaces POL-RST-09 §1.1 and resolves conflicts between POL-REF-01 and POL-SHP-03.

## 1.2 Active Restocking Fee Schedule
- Returns submitted within 14 calendar days of verified delivery (day 0 through day 14 inclusive) incur **0% restocking fee**.
- Otherwise eligible customer-requested returns (such as changed mind) submitted **after 14 calendar days** (day 15 through day 30 for Standard/Premium, or day 15 through day 37 for eligible IN-NE/IN-JK transit-delayed orders) incur a **10% restocking fee** on the actual paid merchandise amount after discounts, excluding delivery charges. This replaces the legacy 15% after 7 days rule in POL-RST-09 §1.1.

## 1.3 Restocking Fee Exemptions
The 10% restocking fee is completely waived (0%) for:
1. Verified defective products (`issue_verification_status = verified`).
2. Verified damaged-in-transit products (`issue_verification_status = verified`).
3. Verified incorrect products delivered (`issue_verification_status = verified`).
4. Enterprise tier accounts (per POL-TIR-07 §3.1).
Unverified claims of defect, damage, or wrong item do NOT qualify automatically and require human review per POL-FRD-04 §2.2.

## 2.1 Non-Refundable Delivery Charges (Customer-Requested Returns)
For customer-requested returns (changed mind), original outbound delivery charges are **non-refundable** and deducted from the total amount actually paid. Total deductions equal the restocking fee plus non-refundable delivery charges plus any other valid policy-based deductions.

## 2.2 Refundable Delivery Charges (Company-Fault & Cancellations)
For verified company-caused issues (verified defective, verified damaged, or verified incorrect item delivered) and pre-shipment cancellations (POL-CAN-08 §2.1), original outbound delivery charges are **fully refundable** (₹0 delivery deduction).

## 3.1 Policy Conflict Precedence Rule
All conflicts are resolved deterministically in this order:
1. Dated Addendum (precedence 100)
2. Fraud Escalation Policy (precedence 80)
3. Specific Exception Policies — Warranty, Regional Exceptions, Account Tier Rules (precedence 70)
4. Operational Fee & Cancellation Policies (precedence 60)
5. General Policies — Refund, Return, Shipping & SLA (precedence 50)
Ties are broken by the newer `effective_date`.
