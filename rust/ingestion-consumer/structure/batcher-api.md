---
id: batcher-api
kind: hierarchy
title: Batcher boundary and driver
summary: The Batcher facade, the task that drives the state machine, and its ports to transport and workers.
parent: batcher
shape: layers
uses:
  - batcher-machine
  - batcher-queues
  - transport
  - workers
members:
  - "src/batcher/**"
owners:
  - "@PostHog/team-ingestion"
status: proposed
---

# Batcher boundary and driver

## Purpose

`Batcher` and `BatcherObserver` are what the rest of the crate sees. `driver.rs` runs one task that feeds inputs to the state machine and performs its effects: sends through the `RequestSender` port (implemented for `GrpcTransport`), reads candidates through the `Workers` port (implemented for `WorkerPoolSource`), emits completions. `worker_pool.rs` gives the current candidates from the registry, narrowed by the aperture.

## Belongs here / does not belong here

Belongs: anything with an effect (a send, a channel, a clock read). Does not belong: a decision about queueing, packing or placement; that is `batcher-machine`, which must stay testable without a runtime. A new file under `src/batcher/` lands here (this unit's glob is the directory, and the tag of `batcher/mod.rs` covers it) until `batcher-machine.md` or `batcher-queues.md` names it: a file is taken to have effects until someone says it has none.

## Dependencies

The only unit of the group that may use `transport`. Uses `workers` for the registry and the routing types.

## Known violations and the plan

Between units, none of its own: `mod.rs` declares `RevokeId`, which the units below import (their violation, see `batcher-machine.md`). Inside: `mod.rs` and `driver.rs` import each other (`mod.rs` builds the `StateMachineDriver`; `driver.rs` imports `RevokeId`, `BatcherCompletion`, `BatcherOutputs` and `make_batch_id` from `mod.rs`). Both go when `RevokeId` moves to `src/types.rs` and the other three move to `batcher/completion.rs`, a file of this unit.
