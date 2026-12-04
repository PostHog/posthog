---
id: batcher
kind: group
title: Batcher
summary: From polled messages to worker requests and back to completions.
parent: ingestion-consumer
shape: layers
order:
  - batcher-api
  - batcher-machine
  - batcher-queues
owners:
  - "@PostHog/team-ingestion"
status: proposed
---

# Batcher

## Purpose

The dispatch orchestration behind one boundary (`batcher/mod.rs` describes it): the consumer submits a poll and receives completions; in between, messages are queued per key, packed into requests, placed on workers, sent, and retried.

## Belongs here / does not belong here

Everything under `src/batcher/`. Three units, top to bottom: the boundary and the task with effects (`batcher-api`), the state machine, whose only side effect is recording metrics (`batcher-machine`), the per-key queues (`batcher-queues`).

## Dependencies

Units outside name the group (`uses: [batcher]`). Inside, each leaf has its own list; only `batcher-api` may use `transport`. No unit of the group knows the consumer loop, `polling`, `settlement` or `config`.

## Known violations and the plan

`batcher-machine` imports from the facade file (see `batcher-machine.md`).
