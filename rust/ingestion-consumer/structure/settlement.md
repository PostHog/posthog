---
id: settlement
kind: hierarchy
title: Settlement
summary: Decides which offsets may be committed, commits them, and pauses a partition at its budget.
parent: ingestion-consumer
shape: layers
uses: []
members:
  - "src/settlement/**"
  - src/committer.rs
  - src/commit_pacer.rs
  - src/ledger_rejection.rs
  - src/partition_budget.rs
  - src/charge_limit.rs
owners:
  - "@PostHog/team-ingestion"
status: accepted
---

# Settlement

## Purpose

Keeps the account, per partition, of what was polled, what is in flight and what is finished, and hands out the offsets that are safe to commit. It holds the budget that pauses a partition when too much of it is uncommitted, the pacing of commits, and the task that performs them and retries a rejected one.

## Belongs here / does not belong here

Belongs: offset accounting, commit pacing, the commit port (`CommitClient`), the retry of a rejected commit and its errors, budgets and charge limits, reporting a ledger rejection. Does not belong: fetching (`polling`), sending (`batcher`), reading settings (`config` builds `BudgetLimits` and `ChargeLimit` and hands them in).

## Dependencies

May use only `vocabulary`. Used by `consumer` and `polling`, and by `config` for the two limit types.

## Known violations and the plan

None.
