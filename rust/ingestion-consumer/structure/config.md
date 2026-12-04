---
id: config
kind: hierarchy
title: Configuration
summary: Environment settings, validated and turned into the settings types of the units below.
parent: ingestion-consumer
shape: layers
uses:
  - settlement
  - batcher-machine
  - batcher-queues
  - workers
members:
  - src/config.rs
owners:
  - "@PostHog/team-ingestion"
status: proposed
---

# Configuration

## Purpose

`Config` is the list of environment variables. Its methods validate combinations of settings and build what the other units take: the batcher state machine, governor settings, the request budget, partition budget, charge limit, the rdkafka client config.

## Belongs here / does not belong here

Belongs: a setting, its default, a rule between settings, a `From<&Config>` for another unit's settings type. Does not belong: a decision at run time.

## Dependencies

It names the settings types of `batcher-machine`, `batcher-queues`, `settlement` and `workers`, so it sits above them. It builds the state machine, not the `Batcher`, so it does not use `batcher-api`. The rule that matters is the other direction: **no unit below `consumer` may import `Config`**. Settings arrive there as values, so those units can be tested without the environment.

## Known violations and the plan

`worker_registry.rs` imports `Config` for `impl From<&Config> for WorkerRegistryConfig` (baseline: upward, and the cycle it closes). The impl moves here; then the entry goes.
