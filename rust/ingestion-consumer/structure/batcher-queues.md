---
id: batcher-queues
kind: hierarchy
title: Key queues
summary: "Per-key message queues: order, claims, replays after a failure, escalation."
parent: batcher
shape: layers
uses: []
members:
  - src/batcher/key_queues.rs
  - src/batcher/request.rs
owners:
  - "@PostHog/team-ingestion"
status: proposed
---

# Key queues

## Purpose

`KeyQueues` keeps each routing key's messages in offset order, lets one run per key be claimed at a time, takes back what a worker did not finish and replays it first, and escalates a key that keeps failing. `request.rs` is a claimed set of runs of one class.

## Belongs here / does not belong here

Belongs: per-key ordering and retry state. Does not belong: which worker gets a request, or how many requests may be out (`batcher-machine`).

## Dependencies

Uses only `vocabulary`. This is the part of the consumer where an ordering bug loses or reorders events, so it depends on nothing that could change under it.

## Known violations and the plan

None between units. Inside: `key_queues.rs` and `request.rs` import each other (`RequestClass` one way, `KeyRun` and `ReadyRun` the other); `RequestClass` moves to `key_queues.rs`.
