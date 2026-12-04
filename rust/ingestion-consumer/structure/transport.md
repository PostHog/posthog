---
id: transport
kind: hierarchy
title: Worker transport
summary: "One gRPC stream per worker: frames out, acks in, readiness of a worker."
parent: ingestion-consumer
shape: layers
uses: []
members:
  - src/grpc_transport.rs
  - src/transport.rs
  - src/readiness.rs
owners:
  - "@PostHog/team-ingestion"
status: proposed
---

# Worker transport

## Purpose

`GrpcTransport` sends a request's messages to one worker as frames on a long-lived stream and resolves each ack as it arrives. `transport.rs` holds the outcome and error types and the split of a body by size; `readiness.rs` waits until workers answer.

## Belongs here / does not belong here

Belongs: the wire (the proto messages, the stream's life, timeouts, the shape of an ack). Does not belong: which worker to send to, or what to do with a failure (`batcher`).

## Dependencies

Uses only `vocabulary`. A worker is a URL here; health and membership are `workers`.

## Known violations and the plan

None.
