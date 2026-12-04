---
id: consumer
kind: hierarchy
title: Consumer loop
summary: The Kafka consumer loop, and the rebalance callbacks it applies.
parent: ingestion-consumer
shape: layers
uses:
  - config
  - polling
  - settlement
  - batcher-api
  - transport
  - workers
members:
  - src/consumer.rs
  - "src/rebalance/**"
  - src/kafka_stats.rs
owners:
  - "@PostHog/team-ingestion"
status: proposed
---

# Consumer loop

## Purpose

`IngestionConsumer` owns the rdkafka client and the one loop that everything passes through: receive, let the polling strategy decide the next step, submit a poll to the batcher, apply completions, commit, pause and resume partitions, and stop. `rebalance/` turns rdkafka's rebalance callbacks into events the loop applies, and tracks the drain of revoked partitions. `kafka_stats.rs` exports the client's statistics.

## Belongs here / does not belong here

Belongs: what must happen on the loop, in loop order; everything that calls the rdkafka consumer (one call is in `settlement` today, see below). Does not belong: when to poll or commit (`polling`), which offsets are safe (`settlement`), how messages reach a worker (`batcher`).

## Dependencies

It is the only unit that drives `polling`, `settlement` and the `batcher` together. It uses the batcher through its boundary only (`batcher-api`: `Batcher`, `BatcherObserver`, the completion types). It reads `Config` in `IngestionConsumer::new` only; tests build it from parts. It uses `transport` for the worker readiness wait and the assignment epoch, and `workers` for `DiscoveryMode` alone.

## Known violations and the plan

None of its own. `rebalance/` imports `RevokeId` from the batcher's boundary file; when `RevokeId` moves to `src/types.rs`, `rebalance/` does not use the batcher. `settlement` uses this unit: `committer.rs` implements the commit call for `StreamConsumer<RebalanceContext>` (see `settlement.md`).
