---
id: vocabulary
kind: vocabulary
title: Shared vocabulary
summary: "Types and recorders every unit may use: the Kafka message, debug events, the order sentinel."
parent: ingestion-consumer
members:
  - src/types.rs
  - src/debug_recorder.rs
  - src/order_sentinel.rs
owners:
  - "@PostHog/team-ingestion"
status: accepted
---

# Shared vocabulary

## Purpose

What every unit speaks in or reports to: `SerializedKafkaMessage`, the group aliases and `RevokeId` (`types.rs`), the debug event recorder behind the `/debug` API (`debug_recorder.rs`), and the per-key order sentinel that checks offsets leave in order (`order_sentinel.rs`).

## Belongs here / does not belong here

Belongs: a type or an observer used by three or more units that needs none of them. Does not belong: a type two units share because one calls the other; that is the callee's boundary. An id belongs here when the caller mints it and the callee only carries it back: `rebalance/` mints a `RevokeId`, and the batcher returns it when the drain is done. An id the callee mints is the callee's boundary.

## Dependencies

Every unit may use it; it uses no unit.

## Known violations and the plan

None.
