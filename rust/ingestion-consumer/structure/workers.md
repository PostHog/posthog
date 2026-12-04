---
id: workers
kind: hierarchy
title: Worker fleet
summary: Which workers exist, which are healthy, and how one is picked.
parent: ingestion-consumer
shape: layers
uses: []
members:
  - src/worker_registry.rs
  - src/discovery.rs
  - src/routing.rs
  - src/aperture.rs
owners:
  - "@PostHog/team-ingestion"
status: proposed
---

# Worker fleet

## Purpose

`WorkerRegistry` tracks each worker's health from probes and from request outcomes, and its drain when it leaves. `discovery.rs` keeps the registry's membership in step with a static list or with EndpointSlices. `routing.rs` picks a worker among candidates; `aperture.rs` gives each consumer replica its slice of the ring.

## Belongs here / does not belong here

Belongs: membership, health, the choice among candidates. Does not belong: sending (`transport`), counting what is in flight per worker (`batcher-machine`).

## Dependencies

Uses only `vocabulary`. In particular not `config`: settings arrive as `WorkerRegistryConfig`.

## Known violations and the plan

`worker_registry.rs` imports `Config` (baseline; see `config.md`).
