# DataForSEO egress

## Identity

DataForSEO meters per account, and PostHog calls it with one account of its own, configured with `DATAFORSEO_LOGIN` and `DATAFORSEO_PASSWORD`.
The whole instance draws from one budget under the key `dataforseo:account:default`.
This is not the data warehouse source in `products/warehouse_sources/sources/dataforseo/`, which runs on the customer's own account and keeps its own client.

## Budget

DataForSEO allows up to 10,000 calls a minute, and up to 30 simultaneous requests per account.
A live call can take up to 120 seconds, so the simultaneous cap binds long before the per-minute one.
A rate window counts request starts and cannot see a call still running, so `dataforseo_request` also holds a slot from `ACCOUNT_IN_FLIGHT` for the whole request.
The account has 30 slots, and the default reserve applies to them too: a `BATCH` call needs one of the first 21, a `NORMAL` call one of the first 27.
A call that finds no free slot raises `DataForSEOEgressBudgetExhausted`, as does every call while Redis cannot count the slots, so an outage never grants a fresh local allowance.
The budget is an operator ceiling read from settings at acquire time:

- `DATAFORSEO_EGRESS_PER_MINUTE_BUDGET` (default 60) spreads calls over the minute.
- `DATAFORSEO_EGRESS_HOURLY_BUDGET` (default 2,000) caps what a runaway caller can spend before anyone notices.
- `DATAFORSEO_EGRESS_DAILY_BUDGET` (default 10,000, about \$40 at the live price) caps a day's spend.

These are the account's limits. A `BATCH` caller stops at 70% of each window under the default reserve: 42 calls a minute, 1,400 an hour and 7,000 a day. The rest is held for a `NORMAL` caller.

Every call is billed, so these numbers cap a bill as much as a rate.
`dataforseo_request` accepts only a live endpoint with one task and no pixel rankings, so one budget unit is one billed task.
The account's daily cost limit, set in the DataForSEO dashboard, is the hard stop: a call past it fails with status `40203`.

## Lanes and callers

The default reserve ladder applies, and `dataforseo_request` defaults to `BATCH`.
The AI visibility citation run (`products/aeo/backend/dataforseo.py`, source `aeo`) calls on `BATCH`, waits for `pace_seconds_dataforseo` before each call, and waits and retries a bounded number of times when the budget sheds a call.
`dataforseo_request` refuses `CRITICAL`, because a call on that lane is never shed and the keyword sent is a prompt a project wrote.

## Rate-limit headers

DataForSEO documents no rate-limit response headers, so the domain declares no gauges.
It answers HTTP 200 and reports throttling in the body: status `40202` when the per-minute limit is exceeded, and `40209` for too many simultaneous requests.
The caller reads both and owns the retry.

## Auth

Every call authenticates with HTTP Basic, the API login and password from the account's API access page.
`dataforseo_request` takes both from the caller and never follows a redirect, so the credentials go only to `api.dataforseo.com`.

## Sources

- [Authentication](https://docs.dataforseo.com/v3/auth/): HTTP Basic with the API login and password.
- [Errors](https://docs.dataforseo.com/v3/appendix/errors/): `40202` for the per-minute limit of 10,000 requests, `40209` for more than 30 simultaneous requests, `40203` for the account's cost limit, `40200` and `40210` for a balance too low.
- [Live ChatGPT LLM Scraper Advanced](https://docs.dataforseo.com/v3/ai_optimization/chat_gpt/llm_scraper/live/advanced/): up to 10,000 calls a minute, one task per live call, execution up to 120 seconds.
- [LLM Scraper pricing](https://dataforseo.com/pricing/ai-optimization/llm-scraper): $0.004 per result in live mode.
- [Google AI Mode SERP API pricing](https://dataforseo.com/pricing/serp/google-ai-mode-serp-api): $0.004 per SERP in live mode.
- [Google Organic SERP API pricing](https://dataforseo.com/pricing/serp/google-organic-serp-api): $0.002 per SERP in live mode, one more base price for the AI Overview, and five times the price when the keyword holds a search operator.
