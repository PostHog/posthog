### personhog-replica cluster

### Requirements

- provides an API contract for eventual person reads, strong reads to non-persons tables, writes to non-persons tables
- provides a cheap, quickly scalable, operationally simple request path for simple data access patterns
- gRPC service

### Person deletes

`DeletePersons` tombstones person and distinct-id rows, and rejects `DELETE_PERSONS_MODE_HARD` with `INVALID_ARGUMENT`.
A hard delete would leave the live ClickHouse rows above a re-created person's version 0.
A tombstone keeps the rows with `is_deleted = true`, the version bumped by one, and person properties scrubbed, and the response reports the versions written so the caller can publish ClickHouse tombstones at exactly those versions.
The row's version counter survives, so a later create on the same key revives it above its own ClickHouse tombstone instead of restarting at version 0.
The tombstone cleanup drain (`DeleteTombstonedPersons`) removes the rows later, once their ClickHouse history is gone.
`DeletePersonsBatchForTeam` always hard-deletes, tombstoned rows included: it serves team teardown, where no sweep would ever clean the tombstones up.
It runs at most `TEAM_DELETE_MAX_CONCURRENT_CHUNKS` chunks of one request at once, apart from the `BULK_MAX_CONCURRENT_CHUNKS` that the other bulk operations use.
A deleted team's rows are seldom cached, so every chunk in flight adds storage read load on the persons writer.
The Django caller also caps the requests in flight across the region with the `TEAM_DELETE_PERSONS_MAX_CONCURRENT_BATCHES` instance setting.

### Query tags

Every statement carries `/* service='personhog-replica', operation='<name>' */` in front, the SQLCommenter shape both pganalyze and pgcollector parse, so load and latency can be cut by code path.
Compile-time checked queries write the tag at the start of the SQL literal; statements built at runtime wrap their SQL in `personhog_common::query_tag!("<name>", sql)`.
The operation is the storage method's name:

- When a method picks one of several statements, the base case keeps the name and the others add what differs, for example `get_distinct_ids_for_person_cursor`.
- When a method runs several statements in sequence, each one adds its step, for example `split_person_lock_distinct_ids`.
- A `SET` statement is named after its setting, for example `lock_timeout`.

A unit test in `src/storage/postgres/mod.rs` fails when a `.sqlx` entry lacks the tag.
See `rust/pgcollector/docs/query-tags.md` for the key vocabulary.

### Follower mode

With `FOLLOWER_ENABLED=true` the replica follows the changelog: it registers for partitions in its own coordination instance (`FOLLOWER_ETCD_PREFIX`), keeps the leader's cache current from the changelog, and answers a read of one person from that cache, so the read shows writes the writer has not applied yet.
The router sends it `GetPerson`, `GetPersonByUuid` and `GetFlagContext` when the call carries the `x-team-id` and `x-person-id` routing headers; without them the call is answered from Postgres as before.
A read the follower cannot answer is answered from Postgres too: a person the cache does not hold, a partition it has not confirmed current within `FOLLOWER_STALENESS_THRESHOLD_MS`, or a replica that is not following yet.
Current means it holds every record Kafka shows as committed, so a write is visible once its transaction's commit marker reaches the partition.
`FOLLOWER_FETCH_MIN_BYTES` makes a broker hold each changelog fetch until it has that many bytes or 100 ms have passed, so a busy changelog costs fewer requests and a record is read up to 100 ms later.
`personhog_follower_reads_total` counts each routed read by how it was answered.
The code is in `personhog-leader/src/follow/` and `src/follower_mode.rs`.

### Flag reads

`ResolvePersonIds` returns the person each distinct ID maps to, and `GetFlagContext` everything else flag evaluation reads about that person. `GetFlagContext` says in `person_source` whether the person came from a follower or from Postgres, and in `follower_age_ms` how current the follower was.

`FLAGS_MAX_PG_CONNECTIONS` above zero gives these two calls a read pool of their own, `flags_replica` in the pool metrics, so flag reads and other reads cannot use up each other's connections. The code is in `src/service/flag_context.rs`.

### Known Implementation Details

```mermaid
---
title: PersonHog Replica Read Path
---
graph TB
    C[Client] -->|"GET /persons?..."| R

    subgraph R[Router]
        direction TB
        PARSE[Parse request] --> DECIDE{Consistent Read/Write?}
        DECIDE -->|"Yes"| LEADER[Route to Leader BE]
        DECIDE -->|"No"| REPLICA[Route to Replica BE]
    end

    REPLICA --> RP1[PersonHog Replica BE]

    RP1 -->|query| PG[(Durable Store Replica)]
    RP1 -->|response| C
```
