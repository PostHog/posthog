# AppsFlyer API inventory

This file covers the raw-data reports that were added on 2026-11-29.
The other reports follow the same pattern. `settings.py` declares them.

All four reports use the Raw Data Pull API v5: `GET https://hq1.appsflyer.com/api/raw-data/export/app/{app-id}/{report}/v5`.

- Auth: `Authorization: Bearer <API token (V2)>`. The account needs the raw data package. The Protect360 reports also need the Protect360 add-on.
- Pagination: none. Each request returns one CSV for a `from`/`to` date window. The source walks 7-day windows over the last 90 days.
- Row cap: `maximum_rows=1000000`. AppsFlyer drops the rows after the cap. The source logs a warning when a window fills it.
- Extra columns: `additional_fields` adds columns that the standard raw schema does not have. Each report has its own allowed values.

| Table                            | Report slug                       | Grain                                                 | Primary key                                | Sync                     | Additional fields                                                                                          | Reference                                                                                                   |
| -------------------------------- | --------------------------------- | ----------------------------------------------------- | ------------------------------------------ | ------------------------ | ---------------------------------------------------------------------------------------------------------- | ----------------------------------------------------------------------------------------------------------- |
| `uninstall_events_organic`       | `organic_uninstall_events_report` | One uninstall of an organic user                      | `appsflyer_id`, `event_time`               | Incremental `event_time` | None                                                                                                       | [Organic uninstalls](https://dev.appsflyer.com/hc/reference/get_app-id-organic-uninstall-events-report-v5)  |
| `blocked_clicks`                 | `blocked_clicks_report`           | One click that Protect360 blocked                     | `appsflyer_id`, `event_time`               | Full refresh             | `blocked_reason`, `blocked_sub_reason`, `blocked_reason_value`, `rejected_reason`, `rejected_reason_value` | [Clicks](https://dev.appsflyer.com/hc/reference/get_app-id-blocked-clicks-report-v5)                        |
| `post_attribution_in_app_events` | `fraud-post-inapps`               | One in-app event of an install found fraudulent later | `appsflyer_id`, `event_time`, `event_name` | Full refresh             | `detection_date`, `fraud_reason`, `rejected_reason`, `rejected_reason_value`                               | [Post-attribution in-app events](https://dev.appsflyer.com/hc/reference/get_app-id-fraud-post-inapps-v5)    |
| `blocked_install_postbacks`      | `blocked_install_postbacks`       | One postback copy sent for a blocked install          | `appsflyer_id`, `event_time`               | Full refresh             | `blocked_reason`, `blocked_sub_reason`, `blocked_reason_value`, `rejected_reason`, `rejected_reason_value` | [Blocked install postbacks](https://dev.appsflyer.com/hc/reference/get_app-id-blocked-install-postbacks-v5) |

## Why three reports are full refresh only

- `blocked_clicks`: a click comes before any install, so a click row has no AppsFlyer ID. A merge on the key would join clicks that have the same second into one row.
- `post_attribution_in_app_events`: AppsFlyer finds the fraud after the event. The `from`/`to` window filters on event time, so an `event_time` watermark skips late detections.
- `blocked_install_postbacks`: AppsFlyer can send one install to more than one partner, and it sends a failed postback again. So the key repeats.

A full refresh pulls about 13 windows on each sync. Each window uses one call of the account's daily report quota.
