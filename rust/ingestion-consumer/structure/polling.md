---
id: polling
kind: hierarchy
title: Polling
summary: "Decides the loop's next step: collect a poll, submit it, commit, or stop."
parent: ingestion-consumer
shape: layers
uses:
  - settlement
members:
  - "src/polling/**"
owners:
  - "@PostHog/team-ingestion"
status: proposed
---

# Polling

## Purpose

A `PollingStrategy` is told what happened (a message arrived, a poll completed, a tick, a rebalance) and answers with the next `Step`. `ContinuousPolling` collects messages into polls within the batch and in-flight limits, tracks polls until every group is settled, and drops messages Kafka delivers twice.

## Belongs here / does not belong here

Belongs: batch limits, the in-flight poll bookkeeping, redelivery filtering. Does not belong: calling Kafka or the batcher; the strategy returns steps and the loop carries them out.

## Dependencies

Uses `settlement` to settle completed runs and to take the commits that are due. The loop charges a poll when it submits it. It must not use `consumer` (the loop calls it, not the reverse) nor the `batcher`.

## Known violations and the plan

None.
