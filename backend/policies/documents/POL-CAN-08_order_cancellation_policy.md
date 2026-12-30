---
doc_id: POL-CAN-08
title: Order Cancellation Policy
version: "1.0"
effective_date: "2025-01-20"
category: operational
precedence: 60
supersedes: []
---

## 1.1 Pre-Shipment Cancellation Eligibility
Orders whose shipment status is `processing` (not yet dispatched or handed to the courier) may be cancelled upon customer request subject to mandatory human approval. Orders that are already `shipped` or `delivered` cannot be cancelled via this policy and must follow return/refund rules instead.

## 2.1 Full Refund for Pre-Shipment Cancellations
When an order is cancelled prior to shipment, the customer receives a full refund of 100% of the total amount actually paid, including original delivery charges, with a 0% restocking fee.

## 2.2 Partial Failure During Cancellation
If shipment cancellation succeeds in the logistics system but refund execution fails or times out, operations must NOT leave the order silently half-finished and must NOT re-cancel the already cancelled shipment. Instead, the system must record the partial status, check the database to confirm whether the refund committed using the preserved idempotency key, and either complete recovery or escalate clearly to human operations.
