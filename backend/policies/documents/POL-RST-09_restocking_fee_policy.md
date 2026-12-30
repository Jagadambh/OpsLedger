---
doc_id: POL-RST-09
title: Restocking Fee Policy
version: "1.2"
effective_date: "2025-06-01"
category: operational
precedence: 60
supersedes:
  - "POL-REF-01 §2.1"
---

## 1.1 Legacy 15% Restocking Fee Rule (Partially Superseded)
Under this earlier v1.2 policy dated 2025-06-01, a 15% restocking fee applied to all customer-requested returns submitted more than 7 calendar days after delivery, with no Enterprise tier waiver. **IMPORTANT:** This rule is partially superseded by Dated Policy Addendum POL-ADD-10 (effective 2026-09-01), which changes the grace window to 14 days, reduces the fee rate to 10%, and grants exemptions for Enterprise customers and verified company-fault returns.

## 1.2 Calculation Base
Restocking fees are always calculated exclusively on the actual merchandise amount paid after promotional discounts, strictly excluding original delivery charges. A restocking fee may never be applied more than once to the same order.

## 2.1 Rounding Rule
When computing percentage-based restocking fees in INR, backend systems must use exact decimal arithmetic (integer paise or Decimal with ROUND_HALF_UP to the nearest paisa) and never floating-point arithmetic.
