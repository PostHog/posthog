# X Ads API endpoint inventory

These endpoints use the [X Ads API v12 campaign management reference](https://docs.x.com/x-ads-api/campaign-management/reference.md).
All requests use [OAuth 1.0a user authentication](https://docs.x.com/x-ads-api/fundamentals/making-authenticated-requests.md).
The app needs [Standard Access](https://docs.x.com/x-ads-api/fundamentals/accessing-ads-accounts.md#levels-of-access), and the authorized user needs read access to the selected ad account.

| Table                | GET path                                       | One row represents                         | Primary key | Pagination and filters                                                                                 |
| -------------------- | ---------------------------------------------- | ------------------------------------------ | ----------- | ------------------------------------------------------------------------------------------------------ |
| `accounts`           | `/12/accounts`                                 | One ad account                             | `id`        | Filter by the selected `account_ids` value. Follow `next_cursor`.                                      |
| `promoted_accounts`  | `/12/accounts/{account_id}/promoted_accounts`  | One promoted account linked to a line item | `id`        | Follow `next_cursor` for the selected ad account.                                                      |
| `targeting_criteria` | `/12/accounts/{account_id}/targeting_criteria` | One targeting criterion for a line item    | `id`        | Fetch line items in groups of up to 200. Send `line_item_ids` and follow `next_cursor` for each group. |

All three endpoints return `updated_at`, but none documents a timestamp filter. The source uses full refresh for each table.

| Table                       | GET path                                              | One row represents                                 | Primary key | Pagination and filters                                                                                          |
| --------------------------- | ----------------------------------------------------- | -------------------------------------------------- | ----------- | --------------------------------------------------------------------------------------------------------------- |
| `tweets`                    | `/12/accounts/{account_id}/tweets`                    | One published Post of the full promotable user     | `id`        | Send `tweet_type=PUBLISHED`, `timeline_type=ALL` and `trim_user=true`. Follow `next_cursor`. No `with_deleted`. |
| `custom_audiences`          | `/12/accounts/{account_id}/custom_audiences`          | One custom audience that the ad account owns       | `id`        | Send `with_deleted=true`. Follow `next_cursor`.                                                                 |
| `scheduled_promoted_tweets` | `/12/accounts/{account_id}/scheduled_promoted_tweets` | One scheduled Post linked to a line item           | `id`        | Send `with_deleted=true`. Follow `next_cursor`.                                                                 |
| `tracking_tags`             | `/12/accounts/{account_id}/tracking_tags`             | One third-party tracking tag linked to a line item | `id`        | Send `with_deleted=true`. Follow `next_cursor`.                                                                 |

The [sorting guide](https://docs.x.com/x-ads-api/fundamentals/sorting.md) lists no `sort_by` attributes for these four collections, so the source sends none.
None of them documents a timestamp filter, so each table uses full refresh.
The tweets endpoint returns `created_at` as `Tue Aug 27 22:22:12 +0000 2019`. The source converts it to an ISO 8601 UTC timestamp.
`custom_audiences` uses the default `permission_scope=OWNER`, so audiences that other accounts share with this one are not imported.

The source does not import `/12/accounts/{account_id}/account_history`. That beta endpoint requires allowlisting and an `entity_id` for each request.
