---
id: ingestion-consumer
kind: root
title: ingestion-consumer
summary: Reads events from Kafka, sends them to the Node workers over gRPC, commits what they finished.
shape: layers
order:
  - app
  - consumer
  - config
  - polling
  - settlement
  - batcher
  - transport
  - workers
  - vocabulary
owners:
  - "@PostHog/team-ingestion"
status: proposed
---

# ingestion-consumer

## Purpose

The Rust consumer in front of the Node ingestion workers. It polls one Kafka topic, queues each key's messages in order, packs them into requests, sends each request to a worker over a gRPC stream, and commits an offset once everything before it is finished. This directory declares the crate's structure: one doc per unit, the front matter read by the structure check, the body read by people.

## Belongs here / does not belong here

Every non-test `.rs` file under `src/` belongs to exactly one leaf unit. Membership is written twice, and the two must agree: a `members` glob in the unit's doc (relative to the crate; what the check reads today), and a tag comment in the code, `// @hierarchy <unit id>`, on the first line of a file. A tag on a `mod.rs` covers its directory; a file's own tag wins. Test code is outside the structure: `#[cfg(test)]` modules, the files they declare (`batcher/fleet_tests.rs`, `batcher/test_support.rs`, `polling/harness.rs`, `settlement/fakes.rs`) and `tests/`.

## Dependencies

The order above is top to bottom. Every leaf has a `uses` list (its own, never inherited from the order), so the rule is explicit: a unit may use the units its list names, and `vocabulary`. Read the order as the picture and the lists as the law; the check reports a list entry that the order draws above its user.

In one paragraph: `app` wires everything. `consumer` owns the loop and talks to `polling`, `settlement` and the `batcher`. `config` turns environment settings into the settings types of the units below it; nothing below `consumer` reads `Config`. `settlement`, `transport` and `workers` use nothing but `vocabulary`: each can be read and tested alone. Inside `batcher`, only `batcher-api` knows the transport.

## Known violations and the plan

`baseline.toml` holds them. At the start: `workers` reads `Config` (one line in `worker_registry.rs`), and `batcher-machine` imports its boundary types from the facade file `batcher/mod.rs`. Both close a cycle between units. Each unit's doc says how it goes away.

## Status

Every doc says `status: proposed`: findings are warnings. When the baseline is empty, the docs change to `status: accepted` and the check fails on a new violation.

## The tree

```text
ingestion-consumer (root, layers)
  app (hierarchy; uses consumer, config, batcher, transport, workers)
  consumer (hierarchy; uses config, polling, settlement, batcher, transport, workers)
  config (hierarchy; uses settlement, batcher, workers)
  polling (hierarchy; uses settlement)
  settlement (hierarchy; uses nothing)
  batcher (group, layers)
    batcher-api (hierarchy; uses batcher-machine, batcher-queues, transport, workers)
    batcher-machine (hierarchy; uses batcher-queues, workers)
    batcher-queues (hierarchy; uses nothing)
  transport (hierarchy; uses nothing)
  workers (hierarchy; uses nothing)
  vocabulary (vocabulary)
```

Check, from a checkout of posthog-harness: `node tools/entity-graph/src/structure-check.ts --repo <posthog> --lang rust --package rust/ingestion-consumer --docs rust/ingestion-consumer/structure --tree`. On Rust this command still judges references from `#[cfg(test)]` modules (false `upward` findings) and does not resolve `ingestion_consumer::…` paths in `main.rs`, and it does not read the tag comments yet.
