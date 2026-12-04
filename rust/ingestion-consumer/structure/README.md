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

The order above is top to bottom. Every leaf except `vocabulary` has a `uses` list (its own, never inherited from the order), so the rule is explicit: a unit may use the units its list names, and `vocabulary`. Read the order as the picture and the lists as the law; the check reports a list entry that the order draws above its user.

In one paragraph: `app` wires everything. `consumer` owns the loop and talks to `polling`, `settlement` and the `batcher`, the last through its boundary (`batcher-api`) only. `config` turns environment settings into the settings types of the units below it; nothing below `consumer` reads `Config`. `transport` uses nothing but `vocabulary`, and so will `settlement` and `workers` when their known violations are fixed: each can then be read and tested alone. Inside `batcher`, only `batcher-api` knows the transport.

## Known violations and the plan

`baseline.toml` holds them. At the start: `workers` reads `Config` (one line in `worker_registry.rs`), and `batcher-machine` imports `RevokeId` from the facade file `batcher/mod.rs`. Both close a cycle between units. Each unit's doc says how it goes away.

One violation is not in `baseline.toml`, because the check does not see it: `settlement` uses `consumer`. `committer.rs` has `impl CommitClient for StreamConsumer<RebalanceContext>`, and `RebalanceContext` is in `rebalance/`. The tool does not count a type argument in an `impl` header as a reference, so the check reports neither the `upward` reference nor the cycle it makes. A baseline entry for it would be reported as `stale-allow`. See `settlement.md`.

## Status

Every doc says `status: proposed`: findings are warnings. When the baseline is empty, the docs change to `status: accepted` and the check fails on a new violation.

## The units and their files

Kinds: a `hierarchy` is a leaf unit that holds files, a `group` holds units, and a `vocabulary` holds files that every unit may use. Paths are under `src/`.

| unit | kind | files | may use (and `vocabulary`) |
| --- | --- | --- | --- |
| `app` | hierarchy | `main.rs`, `lib.rs`, `startup_gate.rs`, `debug_api.rs` | consumer, config, batcher, transport, workers |
| `consumer` | hierarchy | `consumer.rs`, `rebalance/`, `kafka_stats.rs` | config, polling, settlement, batcher-api, transport, workers |
| `config` | hierarchy | `config.rs` | settlement, batcher-machine, batcher-queues, workers |
| `polling` | hierarchy | `polling/` | settlement |
| `settlement` | hierarchy | `settlement/`, `committer.rs`, `commit_pacer.rs`, `ledger_rejection.rs`, `partition_budget.rs`, `charge_limit.rs` | nothing |
| `batcher` | group | the three units below | |
| `batcher-api` | hierarchy | `batcher/` (every file no other batcher unit names): `mod.rs`, `driver.rs`, `worker_pool.rs` | batcher-machine, batcher-queues, transport, workers |
| `batcher-machine` | hierarchy | `batcher/`: `state_machine.rs`, `drains.rs`, `in_flight.rs`, `governor.rs`, `packer.rs`, `retry_policy.rs`, `worker_assigner.rs` | batcher-queues, workers |
| `batcher-queues` | hierarchy | `batcher/`: `key_queues.rs`, `request.rs` | nothing |
| `transport` | hierarchy | `grpc_transport.rs`, `transport.rs`, `readiness.rs` | nothing |
| `workers` | hierarchy | `worker_registry.rs`, `discovery.rs`, `routing.rs`, `aperture.rs` | nothing |
| `vocabulary` | vocabulary | `types.rs`, `debug_recorder.rs`, `order_sentinel.rs` | nothing |

## The tree

```text
ingestion-consumer (root, layers)
  app (hierarchy; uses consumer, config, batcher, transport, workers)
  consumer (hierarchy; uses config, polling, settlement, batcher-api, transport, workers)
  config (hierarchy; uses settlement, batcher-machine, batcher-queues, workers)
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

Check, from a checkout of posthog-harness: `node tools/entity-graph/src/structure-check.ts --repo <posthog> --lang rust --package rust/ingestion-consumer --docs rust/ingestion-consumer/structure --tree`. At posthog-harness `5e249de` this command is wrong on a Rust crate in two ways. It counts references from `#[cfg(test)]` modules, so it reports six `upward` findings, a larger cycle and a `stale-allow` that are not real. It misses references from `main.rs` through `ingestion_consumer::…`. It does not read the tags.
