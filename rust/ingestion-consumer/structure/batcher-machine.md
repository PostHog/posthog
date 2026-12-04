---
id: batcher-machine
kind: hierarchy
title: Batcher state machine
summary: Decides what to send to which worker and when to retry; returns effects. Its only side effect is metrics.
parent: batcher
shape: layers
uses:
  - batcher-queues
  - workers
members:
  - src/batcher/state_machine.rs
  - src/batcher/drains.rs
  - src/batcher/in_flight.rs
  - src/batcher/governor.rs
  - src/batcher/packer.rs
  - src/batcher/retry_policy.rs
  - src/batcher/worker_assigner.rs
owners:
  - "@PostHog/team-ingestion"
status: proposed
---

# Batcher state machine

## Purpose

`BatcherStateMachine` takes inputs (groups, a settled or failed request, a revoke, a wakeup) and returns `Effects`. Its parts: the packer, the worker assigner, the governor (how many requests may be out), in-flight requests, partition drains, the retry policy.

## Belongs here / does not belong here

Belongs: a decision that can be tested with a value in and a value out. Does not belong: I/O, channels, tasks, clock reads (the time is an argument). It records metrics (`state_machine.rs`, `packer.rs`): its only side effect.

## Dependencies

Uses `batcher-queues`, and from `workers` the routing types (`Candidate`, `Router`, `WorkerId`). It must not use `batcher-api`: the machine does not know who drives it.

## Known violations and the plan

`drains.rs` and `state_machine.rs` import `RevokeId` from `batcher/mod.rs`, a file of `batcher-api` (baseline: two upward entries, one cycle). `RevokeId` moves to `src/types.rs` (`vocabulary`); then the entries go.
