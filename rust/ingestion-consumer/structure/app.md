---
id: app
kind: hierarchy
title: Process
summary: "The binary: startup order, the health and debug HTTP server, the startup gates."
parent: ingestion-consumer
shape: layers
uses:
  - consumer
  - config
  - batcher
  - transport
  - workers
members:
  - src/main.rs
  - src/lib.rs
  - src/startup_gate.rs
  - src/debug_api.rs
owners:
  - "@PostHog/team-ingestion"
status: accepted
---

# Process

## Purpose

The composition root. `main.rs` reads the config, builds each part once in a fixed order (registry, peer tracking, transport, batcher, discovery, HTTP server, gates, consumer) and hands the parts to each other; `async_main` is that order; the longer stages are functions below it. `debug_api.rs` is the `/debug` routes (load, state, the SSE event feed) and their auth check; it is a module of the binary, not of the library. `startup_gate.rs` holds readiness closed until the consumer may take traffic.

## Belongs here / does not belong here

Belongs: wiring, process-wide setup (logging, metrics recorder, TLS provider), the HTTP routes. Does not belong: a rule of the pipeline. If a decision is needed in a test, it belongs in the unit that owns it.

## Dependencies

May use every unit except `polling` and `settlement`, which only `consumer` drives. Nothing uses `app`.

## Known violations and the plan

None.
