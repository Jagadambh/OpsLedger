---
doc_id: POL-REG-06
title: Regional Exceptions Policy
version: "1.1"
effective_date: "2025-07-01"
category: exception
precedence: 70
supersedes: []
---

## 1.1 Supported Domestic Regions
OpsLedger Commerce officially supports domestic Indian fulfillment hubs: IN-DL, IN-MH, IN-KA, IN-TN, IN-WB, IN-GJ, IN-TS, and designated remote hubs IN-NE (Northeast India) and IN-JK (Jammu & Kashmir).

## 1.2 Remote Hub Transit-Delay Grace Extension
Orders delivered to remote hubs `IN-NE` or `IN-JK` that carry a verified `transit_delayed = 1` shipment flag receive an additional 7 calendar days added to their applicable general return window (30 + 7 = 37 days for Standard/Premium; 45 + 7 = 52 days for Enterprise). Orders to `IN-NE` or `IN-JK` without a verified transit delay flag receive the standard return window with no extension.

## 2.1 Heavy Item Pickup in Remote Hubs
Returns for furniture or oversized appliances delivered to `IN-NE` or `IN-JK` require scheduled courier pickup arranged by operations rather than drop-off. Outbound delivery charge refundability still follows POL-ADD-10 §2.1 and §2.2.

## 3.1 Unsupported International Regions
Orders shipped outside supported domestic regions (for example, `EU-DE` or other international destinations) do not have published regional return exceptions in this knowledge base. Agents must honestly state "I don't know" regarding international statutory return laws and escalate to the International Compliance Team.
