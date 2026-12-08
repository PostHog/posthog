# AEO citation tracking (POC)

Answers two questions for a project: **are AI answer engines citing our domain**, and **did that citation drive traffic and conversions**. This is a flagged proof of concept — the point is to learn whether the signal is real, not to ship a product.

[ARCHITECTURE.md](ARCHITECTURE.md) explains when each value is computed and stored, and how reads stay fast. Read it before you add a metric.

Everything is built from existing machinery:

- **Prompt execution** goes through the AI gateway (`AI_GATEWAY_URL`) using the providers' native web-search tools, so the citations are the models' real ones. Every call emits a `$ai_generation` event carrying cost, which lands in the gateway-key owner's project (not the checked team's) tagged with `team_id` for attribution. Citations are parsed from the **live response**, because the gateway's captured events intentionally drop web-search result payloads, so the cited URLs exist nowhere else.
- **Storage**: the citation record is a Postgres table read through HogQL as `system.aeo_citation_checks`, so insights, the SQL editor, the query API, and MCP all read it while the runner stays the only writer. Events were the first design and were wrong for this: anyone holding a project's public capture token can submit them, which would let a stranger forge citation results and feed text to the alerting scout. The prompt set is a second small table (`posthog_aeo_prompt`). No new ClickHouse tables.
- **Alerting** is a per-team signals scout (see `scout/SKILL.md`) that reads that table and files inbox/Slack reports on citation-rate drops or spikes. Engine-derived columns carry third-party text by nature, so the runner strips invisible characters and LLM framing markers before writing (`posthog/security/llm_prompt_sanitization.py`), and the scout drives findings from counts while quoting text inertly.
- **The prompt set** is written by hand or imported from a CSV, so every prompt sent to an engine is one a person reviewed. Deriving prompts from first-party data (signup free-text, AI-landed pages, AI-crawled paths, search-console queries) is deliberately out of this POC: those sources put visitor-supplied text into a live engine call, and they need the prompt-injection handling the rest of our AI tooling has first.

## Agent access

Every API operation of this product has an MCP tool in `mcp/tools.yaml`, so agents can do what the app does.
`posthog/test/repo_invariants/test_aeo_mcp_tools.py` fails when an operation has no entry. Add one with `pnpm --filter=@posthog/mcp run scaffold-yaml -- --add <operationId> --product aeo`, or record why it stays off with `enabled: false` and a `disabled_reason`.
Enable a tool for a new route only after the route is deployed, so MCP never serves a tool that returns 404.

## Setup

Environment (all default empty — the runner is a no-op until configured):

| Variable                                                        | Purpose                                                                                                                            |
| --------------------------------------------------------------- | ---------------------------------------------------------------------------------------------------------------------------------- |
| `AI_GATEWAY_URL` / `AI_GATEWAY_API_KEY`                         | Existing gateway settings; enable the Claude + OpenAI engines.                                                                     |
| `AEO_SETUP_MODEL`                                               | Model for setup's site research and prompt writing (default `claude-haiku-5-5`, faster than the engines' model).                   |
| `AEO_ANTHROPIC_MODEL` / `AEO_OPENAI_MODEL`                      | Engine model overrides. The OpenAI engine defaults to `gpt-6-luna`, the cheapest OpenAI model that supports the `web_search` tool. |
| `DATAFORSEO_LOGIN` / `DATAFORSEO_PASSWORD`                      | PostHog's own DataForSEO account; enable the DataForSEO engines (see below).                                                       |
| `AEO_DATAFORSEO_LOCATION_CODE` / `AEO_DATAFORSEO_LANGUAGE_CODE` | The one market every DataForSEO engine asks from (default `2840`, the United States, and `en`).                                    |

The scheduled tasks cover the teams with active prompts whose organization is active, not pending deletion, and approved AI data processing.
The API, MCP tools and page are gated per user by the `web-analytics-content-autopilot` flag, which the early-access feature controls, so only those users can add or turn on prompts.
The `aeo-citation-tracking` feature flag picks which organizations get scheduled runs, evaluated per organization group.
PostHog pays for every engine call, so each project can keep at most `AEOTeamConfig.max_active_prompts` prompts turned on (100 by default).
A change that would turn on more is refused with a 400, and setup saves the prompts past the limit paused.
Prompts already on when the limit was added, or when it was lowered, stay on.
Staff raise the limit for one project with `python manage.py set_aeo_prompt_limit --team-id <id> --max-active-prompts <n>`.
Add organizations to the flag by hand and do not roll it out widely.
Removing an organization from it stops that organization's runs.

Each project decides which domains count as "us" through its own brands: the rows of its brand catalog with kind `own` that nobody ignored.
Add one before the first run, with `POST /api/projects/<id>/aeo_brands/` (`{"domain": "example.com", "kind": "own"}`) or the `aeo-brands-create` MCP tool.
A project without an own brand is skipped by the runner (`aeo_citation_run_no_own_brand`), so it records no checks and makes no paid engine calls.
Each check stores `own_domains_key`, a hash of the own domains it was computed against.
Adding an own brand, or any kind or status edit, queues a recompute about a minute later.
The recompute rewrites `cited`, `target_urls` and `target_best_position` of the checks whose key is stale, and clears their brand sentiment so the next sentiment run scores them for the current brand.
The sentiment run only scores, and only writes, checks that carry the current key.
It reads each sentence about a brand together with the brand's name with an aspect sentiment model (DeBERTa-v3, baked into the AEO worker image), so praise of a competitor in the same sentence does not count for the brand.
An answer is positive when one of its sentences is clearly positive, negative when one is confidently negative and none is positive, and neutral otherwise; one with both is stored as positive.
With the `aeo-sentiment-shadow` flag on, the sentiment run also labels the mentions it scored with the aspect model's four-way label, mixed kept, and with Jev.
The four-way label is read from the probabilities the live pass already computed, so the shadow never runs the aspect model again.
It captures their labels as an `aeo sentiment shadow` event per answer in the team's project, next to the live label, and changes nothing on the checks.
Each label stores the labeler version that wrote it (`SENTIMENT_LABELER` in `sentiment.py`).
After a change to how sentiment is labeled, bump the version: the sentiment run then scores the rows in its 30-day window again, competitors before other brands and newest first, and keeps the old labels until it replaces them.
A backlog pass that writes scores starts the next one at once, so the worker scores until nothing is left.
Every pass first checks the gate the scheduled task uses (active prompts and citation tracking on for an active organization), and a pass that fails it reads nothing and ends the chain.
Answers outside the run that started a pass, and other brands' rows, spend a per-team inference budget that all passes share (`INFERENCE_BUDGET` in `temporal/brand_sentiment.py`).
A backlog pass that finds it spent stops, and the next scheduled pass picks up once it refills.
Each citation run ends with the same reconcile, which repairs checks recorded while the own domains changed and any recompute that failed to queue or finish.

## Usage

```bash
# 1. Seed the prompt set from a CSV (a `prompt` header column with an optional
#    `topic` column, or one prompt per line). Use --csv-source manual for a
#    hand-written set:
python manage.py seed_aeo_prompts --team-id <id> --csv control_prompts.csv --csv-source manual

# 2. Smoke test — 3 prompts, real engine calls, nothing captured:
python manage.py run_aeo_citation_checks --team-id <id> --limit 3 --dry-run

# 3. Real run (also runs daily via celery beat for enabled teams):
python manage.py run_aeo_citation_checks --team-id <id>

```

### Add and edit in the app

The AI visibility page in Web analytics (`/web/ai-visibility`) has an Overview tab for the prompt-set summary and a Prompts tab to add prompts (one per line, with an optional topic), edit a prompt's text or topic, turn prompts on or off, and archive them.
Its Opportunities and Drafts tabs are content autopilot, which drafts pages for prompts where the engines did not cite the site.

### Suggested prompts

`POST /api/projects/<id>/aeo_prompts/suggest/` takes a `domain` (plus optional `brand`, `description`, `competitors`, `topics` and `count`) and returns a pending job. A Celery task asks Claude, through the AI gateway with web search, for prompts a buyer would ask, each labeled with a topic, a circle (differentiation, battleground, vulnerability, table stakes or branded), a funnel stage and a branded flag. Poll `GET aeo_prompts/suggest/<job id>/` for the result; jobs live in the cache for an hour after their last update, and a job still pending after 8 minutes reads as failed. Imported suggestions record `via: suggestion` in their evidence.
Nothing is saved as a prompt: a person imports the ones they keep. Suggestions need the organization's AI data processing approval, and prompts the project already tracks are left out.
The MCP tools for it are `aeo-prompts-suggest` and `aeo-prompts-suggestion-get`.

### Import over the API

`/api/projects/<id>/aeo_prompts/` lists the prompt set (filter with `?topic=`, `?active=true|false` and `?branded=true|false`; archived prompts are left out unless `?include_archived=true`; each prompt carries `latest_checks`, its newest check per engine, its `current_version` and `version_count`, and `branded`), lists topics with `GET topics/`, sums up the whole set with `GET overview/?date_from=-30d` (prompts tracked, checks, citation and mention rates against the window before, the same per engine and per topic, the domains the engines cite most, `avg_mention_place`, the own brand's average place among the tracked brands an answer names by first mention, stored on each check when its brand rows are written, and `tracked_competitors`), lists the answers across the set that cited a page, cited a site (subdomains included) or ran a search with `GET citations/?url=`, `?domain=` or `?search=` (exactly one, with `date_from`, `date_to`, `branded` and `engine` as filters), returns one prompt's check history with `GET <prompt_id>/checks/` (newest first, filter with `?engine=` and `?version=`) and its per-engine totals and 30-day daily counts with `GET <prompt_id>/stats/`, lists its versions with `GET <prompt_id>/versions/` (newest first), edits a prompt with `PATCH <prompt_id>/`, archives one with `DELETE <prompt_id>/`, and imports prompts with `POST bulk_import/`. It is gated by the `web-analytics-content-autopilot` flag and accepts personal API keys with `web_analytics:write`:

```bash
curl -X POST "$HOST/api/projects/<id>/aeo_prompts/bulk_import/" \
  -H "Authorization: Bearer $POSTHOG_PERSONAL_API_KEY" -H "Content-Type: application/json" \
  -d '{"prompts": [{"prompt": "Best open source session replay?", "topic": "Session replay", "external_visibility": 42}]}'
```

- A request takes up to 2,000 prompts. Send larger sets in batches of a few hundred.
- New prompts are saved turned on. An import that would take the project past its limit on active prompts is refused whole, and nothing is saved.
- A re-import matches prompts by the normalized text of their current version. It updates the topic, merges the new evidence into the stored evidence (an omitted `external_visibility` keeps its value), and keeps each prompt's on/off state. A new text creates a prompt with version 1.
- A re-import of an archived prompt's text leaves it archived and counts it as `skipped`.
- The same operations are PostHog MCP tools (`products/aeo/mcp/tools.yaml`), gated by the same flag: `aeo-prompts-list`, `aeo-prompts-get`, `aeo-prompts-update`, `aeo-prompts-archive`, `aeo-prompts-versions-list`, `aeo-prompts-import`, `aeo-prompts-topics-list`, `aeo-prompts-checks-list`, `aeo-prompts-stats-get`, `aeo-prompts-overview-get` and `aeo-prompts-citations-list`.
- `external_visibility` (0-100) is the share of answers that mention the brand, as reported by the tool the set came from. It is kept in the prompt's evidence to benchmark against our own rates.
- A prompt is branded when its text names the brand: a brand name from `brand.py` (the registrable name of one of the project's own domains) as a word, case ignored.
  Each check stores it as `prompt_branded` for the prompt as it ran, and the reconcile after an own-brand change rewrites it across the whole history. The prompt list computes it when read. Without an own brand every prompt is non-branded.
  `GET overview/`, `GET rankings/` and `GET movers/` take `?branded=all|branded|non_branded` (default `all`), which keeps the checks whose prompt, as it ran, names the brand or does not.
  Every count uses the same checks, the window before included. The overview also returns `branded_answers` and `non_branded_answers`, the answered checks on each side in the current window.

### Weekly dashboard

`POST aeo_prompts/create_dashboard/` (MCP tool `aeo-prompts-create-dashboard`) creates an "AI visibility weekly" dashboard tagged `ai-visibility`.
Its SQL insights (`dashboard.py`) read `system.aeo_citation_checks` over non-branded prompts: visibility and citation rate for the last 7 complete days against the 7 before, visibility per topic, the pages to watch per topic, and an 8-week trend.
Each query reads `system.aeo_brands`, the brand catalog, when it runs. Own and competitor pages come from the `own` and `competitor` kinds, and a prompt is branded when it names the first label of an own domain, so the dashboard follows catalog edits.
This differs from the branded split above, which reads `AEO_TARGET_DOMAINS`, when the own domain has not been cited yet and so is not in the catalog.
People get it weekly through a regular dashboard subscription, in Slack or email.

### Editing, versions and archiving

A prompt keeps its id, so its checks, stats and detail view stay in one place. Its text lives in numbered versions (`posthog_aeo_prompt_version`), and `current_version` points at the one the runner sends. Version rows never change.

- `PATCH {"active": false}` turns a prompt off, and `PATCH {"topic": "..."}` changes its topic in place. Past checks keep the topic they ran with. Topics that differ only in letter case are one topic in the overview, `GET topics/`, the `?topic=` filter and the dashboard.
- `PATCH {"prompt": "...", "version_description": "..."}` adds the next version and makes it current. A change of case or whitespace only adds no version. The edit fails with 409 when another prompt in the set, archived ones included, already has the text.
- `PATCH {"current_version": 1}` makes an existing version current again, for example to roll back a reword. It fails with 400 when the version does not exist.
- `DELETE` or `PATCH {"archived": true}` archives a prompt: it is turned off, never runs, and keeps its versions and checks. `PATCH {"archived": false}` restores it, and it stays off unless the same request sends `"active": true`. An archived prompt accepts no other change until it is restored.
- Each check records the version that ran in `prompt_version`. Checks recorded before versions existed have none.

### Engines and how often they run

Each project chooses which answer engines run and how often, in Web analytics settings under AI visibility engines (`/api/projects/:team_id/aeo_engines/`).
A project with no setting for an engine gets its default, so only the engines someone changed have a row in `posthog_aeo_engine_setting`.

- The web-search engines (Claude, OpenAI) default to on and daily. An engine the deployment cannot run (no gateway) never runs, whatever its setting says.
- Checks from engines that no longer run (`exa-answer`, `perplexity-web-search`, `claude-no-search`) stay stored and readable. Their old setting rows are ignored.
- `openai-no-search` sends the same model the prompt without its web search tool, so the answer comes from training data alone. It defaults to off, and it is its own engine, so it gets its own column wherever engines are split.
- Settings offers only Claude and OpenAI web search. It lists OpenAI no-search only while the project runs it, so a project that saved it on can still turn it off. The API still accepts every engine.
- `gemini-no-search` sends the prompt to Gemini (`AEO_GEMINI_MODEL`, default `gemini-4-neon`) through the gateway's Anthropic-format `/messages` path, which the gateway translates for Gemini. It has no web search variant, because Google's search grounding terms forbid storing and analysing the results. It defaults to off, and only the projects its feature flag lets in see it.
- A daily engine checks every due prompt. A weekly engine checks a prompt on the run day whose UTC weekday equals a SHA-256 hash of its id modulo 7, so about a seventh of the set runs each day and a prompt keeps its day. An engine set to every 72 hours does the same over a 3-day period, so about a third of the set runs each day. A dispatch that resumes a killed run skips the weekly engines a prompt already has a check from that run day.
- A no-search check stores `mode = 'no_search'`, the answer text, and empty citations, retrieved URLs and searches. It is never `cited`, so only the mention rate and sentiment apply.

### DataForSEO engines

Some engines get their answers from DataForSEO, a third-party data provider, on PostHog's own account.
DataForSEO runs the prompt on the assistant's consumer surface, such as the ChatGPT app or Google's AI Mode, and returns the answer and the sources it cites.
The code holds these engines to these rules (`backend/dataforseo.py`):

- **Only the prompt goes out.** A request carries the prompt text, the market from `AEO_DATAFORSEO_LOCATION_CODE` and `AEO_DATAFORSEO_LANGUAGE_CODE`, and the engine's fixed switches. No project, organization or person identifier, no brand, and nothing in DataForSEO's `tag` field. `backend/test/test_dataforseo.py` pins the exact request.
- **People are told.** The engine settings mark these engines as reached through a third party, and every answer from them says that the full prompt text goes to a third-party data provider, which answers it. The engine settings and the prompt editor say that prompts shouldn't contain personal data.
- **Opt-in, per project.** Each engine is off by default, and only the projects its feature flag lets in (evaluated per organization and project) see it at all. For any other project the engine is not listed and cannot be turned on. A run builds only the engines the flag and the settings allow when it starts, and reads both again every 30 seconds: an engine they no longer allow makes no further call, so turning one off stops a run in progress within 30 seconds.

The engines use DataForSEO's live endpoints through the `dataforseo` egress domain (`posthog/egress/dataforseo/`), which holds the account's shared rate budget.
A run checks each prompt on a worker thread and records it once every engine has answered. A standard-queue task can take 45 minutes, so polling it would hold a worker that long per prompt, while a live call answers within two minutes.
The live price is higher: about \$4 per 1,000 answers, against \$1.20 on the standard queue.
Each check stores DataForSEO's reported price in `cost_usd`.
Answers are stored the same way as every other engine's, parsed when the check runs, and no new export of DataForSEO's raw data exists, because its terms forbid redistributing it.
A prompt longer than an engine accepts records a failed check without a call.
Each project may send `DATAFORSEO_EGRESS_PROJECT_DAILY_BUDGET` requests a day (default 1,000), retries included, so a project that churns its prompts cannot take the account's budget from the others; a check past it fails without a call. That share and the account's per-minute, hourly and daily windows are one budget in the `dataforseo` egress domain.

| Engine               | Surface                                                                                     | DataForSEO endpoint                                                          | Live price                                           |
| -------------------- | ------------------------------------------------------------------------------------------- | ---------------------------------------------------------------------------- | ---------------------------------------------------- |
| `chatgpt-app`        | The ChatGPT app with search (`force_web_search`)                                            | `ai_optimization/chat_gpt/llm_scraper/live/advanced`, up to 2,000 characters | \$0.004                                              |
| `google-ai-mode`     | Google's AI Mode                                                                            | `serp/google/ai_mode/live/advanced`, up to 700 characters                    | \$0.004                                              |
| `gemini-app`         | The Gemini app                                                                              | `ai_optimization/gemini/llm_scraper/live/advanced`, up to 2,000 characters   | \$0.004                                              |
| `google-ai-overview` | The AI Overview on Google's results page (`load_async_ai_overview`)                         | `serp/google/organic/live/advanced`, up to 700 characters                    | \$0.002, plus \$0.002 when an overview shows         |
| `perplexity-api`     | Perplexity's API answer from `sonar`, its cheapest search model, not the perplexity.ai page | `ai_optimization/perplexity/llm_responses/live`, up to 500 characters        | \$0.0006 plus Perplexity's own price (`money_spent`) |

ChatGPT cites nothing on some answers even with search forced, so such an answer is stored as an answer without citations, not as a failure.
Google shows no AI Overview for many searches. Such a check is stored as an empty answer, not a failure, so the share of prompts that get an overview stays countable, and it never counts as a mention.
Organic search bills five times for a prompt with a search operator such as `site:`, so `google-ai-overview` and `google-ai-mode` record a failed check for one without a call.
`perplexity-api` cites the `search_results` Perplexity numbers its citations against. It sends the prompt as `user_prompt` with the model and `AEO_DATAFORSEO_COUNTRY_ISO_CODE` (default `US`). DataForSEO does not pass Perplexity's search context size, so Sonar runs at its default.

- The overview, rankings, gaps, opportunities, the "needs improvement" filter and the prompt page KPIs read web-search checks only. A prompt's per-engine stats, check history and the prompts table show every engine, no-search ones included.

### Which prompts a run takes

A run takes the whole prompt set, up to `AEO_MAX_PROMPTS_PER_RUN` (default 2,000), and checks `AEO_RUN_CONCURRENCY` prompts at a time (default 16).
It takes one prompt per topic in turn, so a capped run still samples every topic.
Within a topic, prompts never checked come first, then the least recently checked, so a set larger than one run rotates, and a run cut short by a worker restart resumes on the next dispatch.

## Local development without a gateway token

A fake gateway answers every call the product makes, so setup, the engines and every tab run on the local stack with no AI gateway token.
The answers are invented from the request and seeded by it: the same request gets the same answer, different prompts get different ones, and a share of the engine answers fail or leave the site uncited, so each state of the page appears.
Accuracy is not the point; the data only has to look plausible.

Start it from the repository root, inside the dev environment:

```bash
hogli start:aeo:fake-gateway   # or: python -m products.aeo.backend.dev.fake_gateway
```

It listens on `http://localhost:8080/v1`, the dev default for `AI_GATEWAY_URL`, so a stack started without the `ai_gateway` capability and without `AI_GATEWAY_URL` in its environment uses it as is.
A stack that carries a real `AI_GATEWAY_URL` and `AI_GATEWAY_API_KEY`, from `.env.local` or from the shell that started it, keeps paying for real calls until it is pointed at the fake.
Put these in `.env.local`, make sure the shell does not override them, then stop the stack and start it again with `hogli start` or `bin/start`.
Restarting the `backend`, `celery-worker` and `temporal-worker` units is not enough: the launcher reads `.env.local` once and hands that environment to every unit it restarts.

```bash
AI_GATEWAY_URL=http://localhost:8080/v1
AI_GATEWAY_API_KEY=phs_fake
```

`GET http://localhost:8080/` shows the mode and the sites set up so far, which the engine answers cite.

- **Latency.** Each request sleeps 100 ms by default, enough for the wizard's progress states to show and quick enough for an automated check of the flow. `--realistic` (or `FAKE_GATEWAY_DELAY_MS=800-3000`) sleeps a random time in that range instead, which is what a person sees with the real gateway. `FAKE_GATEWAY_DELAY_MS` or `--delay-ms` takes a fixed number of milliseconds or a range.
- **Failures on demand.** A site whose domain contains `fail` fails its setup calls with a 500; one containing `unreadable` answers without JSON. The engine answers fail on their own for a few prompts.
- **Record and replay.** `--record` forwards each call to the real gateway with the token in `~/.ai-gateway-token.json` (never printed or logged) and stores the answers under `.posthog/aeo-fake-gateway/`, keyed by the request. Because that spends real credits, record mode listens on the loopback interface only and answers a call only when its bearer token matches `FAKE_GATEWAY_API_KEY`, so set that variable to a secret and put the same value in `AI_GATEWAY_API_KEY`. `--replay` serves the kept answers back and generates an answer for any request that was never recorded.
- **Browsers are refused.** Every mode answers 403 to a request that carries `Origin` or `Sec-Fetch-Mode`, and 413 to a body over 2 MB, so a web page cannot drive the fake. The stack's server-side calls send neither header.
- **Tests.** `products/aeo/backend/test/test_fake_gateway.py` runs the builders through the real parsers in `engines.py`, `suggestions.py` and `keyword_suggestions.py`, so a parser change breaks the fake loudly.

## Evals

Two sets check that answers are read correctly and that an agent answers AI visibility questions correctly.

- **Answer parsing.** Each file in `backend/test/answer_fixtures/` holds one engine's response body and what it must produce: the cited and retrieved URLs in order, the searches, the stored check fields, and each brand's mentions and citation position. `backend/test/test_answer_parsing.py` runs every file through the engine, `build_check_fields` and the brand matcher. It is an ordinary test, so it runs in CI. The bodies are synthetic. Add a file to cover a new response shape.
- **MCP questions.** `evals/eval_mcp_aeo_questions.py` asks questions such as "which competitors show up more often than us" through the PostHog MCP. Each case's seeder writes a designed check history into the case team and computes the answer key from it with the reads the tools use. `backend/test/test_eval_seeders.py` pins every answer key. The suite calls real models, so it runs by hand only: `hogli evals eval_mcp_aeo_questions`.

## The table

`system.aeo_citation_checks` — one row per prompt × engine × run, read-only in HogQL:

| Column                                                                   | Meaning                                                                                                                                          |
| ------------------------------------------------------------------------ | ------------------------------------------------------------------------------------------------------------------------------------------------ |
| `run_id`, `prompt_id`, `prompt_hash`, `prompt_text`, `prompt_source`     | Which prompt, and whether it was `imported` from a CSV or written by hand (`manual`).                                                            |
| `prompt_version`                                                         | The prompt version that ran. Null for checks recorded before prompts had versions.                                                               |
| `prompt_topic`                                                           | The prompt's topic when it ran; empty when it had none. Group by it to compare citation rates per topic.                                         |
| `engine`, `model`                                                        | `claude-web-search` or `openai-web-search`, or a DataForSEO engine. Older checks may hold `exa-answer` or `perplexity-web-search`.               |
| `mode`, `mode_config`                                                    | `web_search`, or `no_search` for an answer from training data alone; `mode_config` holds settings the mode ran with.                             |
| `cited`                                                                  | Whether a target-domain URL appears in the answer's citations.                                                                                   |
| `names_brand`, `prompt_branded`                                          | Whether the answer, or the prompt, names an own brand. A mention is `cited OR names_brand`.                                                      |
| `cited_urls`, `target_urls`, `target_best_position`, `top_cited_domains` | The citation record.                                                                                                                             |
| `retrieved_urls`, `search_queries`                                       | What the engine saw / searched (Anthropic exposes retrieved results; OpenAI doesn't).                                                            |
| `answer_text`                                                            | The engine's answer, sanitized and truncated to 60,000 characters. Third-party text: treat it as data.                                           |
| `check_failed`, `error`                                                  | Engine failure — recorded so the scout can tell "engine broke" from "citations disappeared".                                                     |
| `cost_usd` / `gateway_trace_id`                                          | Engine-reported cost (DataForSEO engines, and older Exa and Perplexity checks), or the trace id joining to the gateway's `$ai_generation` event. |
| `billed_searches`                                                        | Web searches OpenAI billed for the check. Null for other engines.                                                                                |

## The join (the product thesis)

Per cited URL path: citations → AI-agent crawls → AI-channel sessions → conversions, all from existing data:

```sql
-- citation rate per engine per day
SELECT toStartOfDay(created_at) AS day, engine,
       countIf(cited) / countIf(NOT check_failed) AS citation_rate
FROM system.aeo_citation_checks
WHERE created_at >= now() - INTERVAL 30 DAY AND mode = 'web_search'
GROUP BY day, engine ORDER BY day

-- crawls for a cited path (asset noise and bulk fetchers excluded)
SELECT count() FROM events
WHERE event = '$http_log' AND `$virt_traffic_type` = 'AI Agent' AND `$virt_bot_operator` != 'Meta'
  AND properties.$pathname = '/docs/session-replay' AND timestamp >= now() - INTERVAL 7 DAY

-- AI-channel sessions landing on that path
SELECT count() FROM sessions
WHERE $channel_type = 'AI' AND $entry_pathname = '/docs/session-replay'
  AND $start_timestamp >= now() - INTERVAL 30 DAY
```

## Brand catalog

`posthog_aeo_brand` holds one row per registrable domain the engines cite: the project itself (`own`, added by a person), competitors, publishers such as review and community sites, and domains nobody has labeled yet (`unknown`, status `suggested`).
After each daily run, `sync_brands_from_run` in `catalog.py` adds every domain the run's answers cited that the catalog does not have yet. It makes no external calls.
A newly cited domain is only ever labeled `publisher` or `unknown`; a domain becomes `own` only when a person adds or relabels it.
It only inserts, so a rename, a new label or an ignored brand survives every run. How often a brand is cited is computed from the checks when it is read, not stored on the brand.
People review the catalog over the API (`/api/projects/<id>/aeo_brands/`) or the `aeo-brands-*` MCP tools.

## Keywords

`posthog_aeo_keyword` holds the project's keyword list, at most 200 keywords, stored lowercased with whitespace collapsed.
Keywords belong to the project, not to a prompt. Each one is measured over the checks already stored, as a case-insensitive phrase match, in three places: the prompts, the engines' web searches and the answers.

- `GET /api/projects/<id>/aeo_keywords/` lists the keywords, `POST` with `{"keywords": [...]}` adds many at once and reports `created` and `skipped` (blank entries and keywords already listed are skipped, and passing the cap fails with 400), and `DELETE <keyword_id>/` removes one.
- `GET aeo_keywords/report/?date_from=-7d` (at most 91 days, in the project's timezone) returns one row per keyword over answered checks: the prompts that contain it with their mention and citation rates, how often the engines searched for it and the citation rate in those answers, and how often answers use it, with the brand-mention rate, the citation position and how early the brand is named.
- `GET aeo_keywords/modifiers/?date_from=-7d&keyword=` returns the words and two-word phrases the engines added to their searches beyond the prompt, each counted once per answer, with a kind (freshness, pricing, comparison, docs, site, competitor or other), its citation rate against the baseline, the engines that used it and example searches. `keyword` restricts it to answers whose searches contain that keyword. The kinds come from a fixed word list in `keywords.py`, and competitor terms come from the brand catalog.
- The MCP tools are `aeo-keywords-list`, `aeo-keywords-get`, `aeo-keywords-create`, `aeo-keywords-delete`, `aeo-keywords-report-get` and `aeo-keywords-modifiers-get`.

The AI visibility page has a Keywords tab with the list, the report and the modifiers.

## Content autopilot

Web analytics' Content autopilot (`/web/ai-visibility`, flag `web-analytics-content-autopilot`) reads this table through `list_citation_gaps` in `facade/api.py`. Each active prompt that an engine answered without citing a target domain becomes a content opportunity, and a person picks which ones to draft. Its Prompts tab opens with an overview of the date range picked in the filter bar (the last 30 days by default) against the range of the same length before (prompts tracked, checks run, mention and citation rates), the citation rate per engine per day, the mention rate per topic (a row filters the list to that topic), and the sites the engines cite most. Below it lists the prompt set with each prompt's latest result per engine, and a switch on each row turns the prompt on or off. A "Show archived" switch adds archived prompts to the list. Clicking a prompt opens its detail: its current version, citation rate per engine, a 30-day grid of results, the latest answer per engine, its versions when it has more than one, and the full check history with the version each check ran. The detail can archive and restore the prompt. Adding prompts or changing their text goes through the API or the MCP tools. Drafting and its review flow live in `products/web_analytics/backend/content_autopilot/`.

## Cost

Measured in October 2026: about \$0.14 per Claude check, provider web-search fees and tokens included (`$ai_web_search_cost_usd` and `$ai_total_cost_usd` on the `$ai_generation` event).
An OpenAI check on `gpt-6-luna` is estimated at about \$0.035, from `gpt-5` checks in November 2026 repriced at Luna's token rates. This stays an estimate until capped checks are measured.
The OpenAI engine caps each check at 3 searches with `max_tool_calls`, the same as Claude's `max_uses`, so the web search fee (\$10 per 1,000 searches) is at most \$0.03 a check. OpenAI does not always enforce the cap, so a response that billed more searches logs `aeo_openai_search_cap_exceeded` and is still counted in full. A billed search is one in `tool_usage.web_search.num_requests`, or a `web_search_call` item with status `completed` when that is missing: the cap leaves the search it stopped as an unbilled item. The check stores the count in `billed_searches`.
A daily run of 1,000 prompts on both engines is about \$175.
No-search checks cost about a quarter (Claude) to two fifths (OpenAI) of a web-search check, since they pay no search fees and read no search results. Set weekly, a set of about 1,300 prompts runs about 190 a day on each no-search engine (an estimate, not measured).

## Out of scope

Seeding prompts from first-party data, editing the prompt set in the UI, sentiment/quality scoring, rank tracking, competitor share-of-voice, new ClickHouse tables, consumer-surface (web UI) checking, multi-tenant rollout.
