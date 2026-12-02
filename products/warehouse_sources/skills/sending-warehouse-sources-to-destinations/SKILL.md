---
name: sending-warehouse-sources-to-destinations
metadata:
  audience: customer
  feature_flag: warehouse-multi-destination
description: >
  Send a data warehouse source's tables to the user's own warehouse (Snowflake, BigQuery, Postgres, Redshift,
  Databricks, S3, Azure Blob storage, MotherDuck and other destinations). Use when the user wants to "sync Stripe to
  Snowflake", "send my source to BigQuery", add a destination, attach sources to one, or fix a destination that is
  failing or paused. Covers reusing or creating a destination through a secure connect link, keeping the source's
  PostHog tables updating, attaching sources, resyncing history, and diagnosing a failing destination. The source
  must exist first: connect it with setting-up-a-data-warehouse-source.
---

# Sending warehouse sources to destinations

Use this skill when the user wants a source's tables in their own Snowflake, BigQuery, Postgres, Redshift, Databricks,
S3, Azure Blob storage or MotherDuck. MotherDuck also needs its own feature flag, so creating one can fail with a 400
on `type` while that flag is off.

## When to use this skill

- The user wants a source's data in their own warehouse or bucket, alongside PostHog or instead of it
- The user wants to attach more sources to a destination that already exists
- A destination shows `status: "failing"` or `"paused"`

To connect the source itself, use `setting-up-a-data-warehouse-source` first.

## Available tools

| Tool                                             | Purpose                                                                                          |
| ------------------------------------------------ | ------------------------------------------------------------------------------------------------ |
| `external-data-destinations-list`                | See existing destinations, including the PostHog warehouse                                       |
| `external-data-destinations-retrieve`            | Read one destination, including its `latest_error`                                               |
| `external-data-destinations-connect-link`        | Secure browser link where the user enters a destination's credentials; returns nothing secret    |
| `external-data-destinations-connect-link-status` | Poll with the link's `connect_token` to get the integration the user saved                       |
| `external-data-destinations-create`              | Create a destination from the integration the connect page saved                                 |
| `external-data-sources-destinations-retrieve`    | See where a source writes                                                                        |
| `external-data-schemas-destinations-retrieve`    | See whether a table follows its source or has its own destination override                       |
| `external-data-destinations-add-sources`         | Attach existing sources to a destination                                                         |
| `external-data-sources-destinations-update`      | Set a source's full destination list, for example to keep the PostHog warehouse before attaching |
| `external-data-destinations-test-connection`     | Diagnose a destination that is failing or paused (does not resume it)                            |

## Workflow

1. Call `external-data-destinations-list` first. If a destination for that target already exists, reuse it, but only
   when its `status` is `healthy`. A `failing` or `paused` one needs fixing first (see
   [Failing or paused destinations](#failing-or-paused-destinations)).
2. Call `external-data-destinations-connect-link` with the `destination_type` (for S3-compatible storage such as R2 or
   MinIO, also pass `integration_kind: "s3-compatible"`). Share `connect_url`. The user must open it while logged in
   to PostHog as the same user this session acts as. The page saves an integration.
3. Call `external-data-destinations-connect-link-status` with the returned `connect_token` every few seconds until
   `status` is `connected` or `expired`. When it is `connected`, confirm `display_name` with the user and use
   `integration_id`. When it is `expired`, get a new link. If the user saved the connection as another PostHog user,
   the page shows the integration id instead: ask the user for it.
4. Ask the user for the target (database and schema, dataset, bucket and prefix, and so on), then call
   `external-data-destinations-create` with `type`, `name`, `integration` and `config`. Creation tests the
   connection for every type except Redshift, and a 400 names the field to fix. A wrong Redshift target only shows up
   when the first sync fails. The target cannot change later, so confirm it before creating.
5. Before you attach a source, check two things and tell the user what you find:
   - Call `external-data-sources-destinations-retrieve`. When `destination_ids` holds only the PostHog warehouse
     destination (`is_posthog_warehouse` in `external-data-destinations-list`), the source may write there by
     default, and attaching would stop its PostHog tables updating. If the user wants to keep them, call
     `external-data-sources-destinations-update` with that same list before step 6: it makes the warehouse an
     explicit link. Skip that call while any destination in `external-data-destinations-list` is paused, because it
     would delete a hidden link to that destination. Tell the user instead. When `destination_ids` is empty, tell
     the user the PostHog tables stop updating.
   - Tables with their own destination override keep it and ignore the new source link. Call
     `external-data-schemas-destinations-retrieve` for the source's tables. Those with `inherits_from_source: false`
     will not reach the new destination.
6. Call `external-data-destinations-add-sources` with the source ids. A source that has already synced sends only
   new rows to the destination. Offer `resync: true` to copy the history, and say that a resync re-reads every row
   (including overridden tables that do not reach the new destination) and bills every destination the source
   writes to.

## Failing or paused destinations

If a destination shows `status: "failing"` or `"paused"`, run `external-data-destinations-test-connection` and relay
the message of the first failed step. Redshift has no test: relay `latest_error` from
`external-data-destinations-retrieve` instead. The test only reports. A paused destination stays paused until the user
fixes the problem and saves it on the warehouse destinations page.

## Important notes

- **A new source syncs to the PostHog warehouse.** That is the default and it needs no setup: a source nobody
  configured destinations for writes there and nowhere else. Sending it to the user's own database is a separate step
  and never something to do as part of creating a source. Adding a destination to a source that has already synced
  leaves the destination holding none of the history until the tables are resynced, and a resync bills every
  destination the source writes to.
