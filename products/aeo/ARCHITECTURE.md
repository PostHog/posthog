# AI visibility architecture

How the AI visibility data is written and read, and the rule that decides where new work goes.
[README.md](README.md) covers setup, the API and the engines.

## The rule

**Store a value when the answer is written. Count stored values when the page is read.**

An answer holds up to 60,000 characters and a check row is wide, so a read that scans answer text or unpacks JSON for every check in a window gets slower with every run.
A page that people open rarely finds few of those rows in the database cache, so a wide read pays for cold disk reads as well.

Two kinds of stored value follow different rules:

- **A fact about the answer** depends only on the answer: its text, the URLs it cites, the searches the engine ran.
  It is written once and never recomputed.
- **A value derived from the project's settings** depends on the answer and on the brand catalog: whether the answer cites or names an own brand.
  It is recomputed when the settings change, by a background task, never by a read.

A classification that only labels a stored fact, such as own, competitor or ignored, is a join against the brand catalog at read time.
The catalog is small, so the join is cheap, and a relabel needs no recompute.

## When each value is computed

| Value                                                                            | Computed                                                                  | Stored in                                                | Recomputed when                                                                                              |
| -------------------------------------------------------------------------------- | ------------------------------------------------------------------------- | -------------------------------------------------------- | ------------------------------------------------------------------------------------------------------------ |
| Answer text, cited URLs, retrieved URLs, search queries                          | During the run, as each engine answers (`engines.py`, `runner.py`)        | `posthog_aeo_citation_check`                             | Never                                                                                                        |
| `cited`, `target_urls`, `target_best_position`, `names_brand`, `prompt_branded`  | With the check, against the own brands of that moment (`engines.py`)      | The check row                                            | The own brands change, and at the end of every run                                                           |
| One row per cited URL, one row per search the engine ran                         | With the check (`write_facts` in `facts.py`)                              | `posthog_aeo_check_citation`, `posthog_aeo_check_search` | Never                                                                                                        |
| `answer_snippet` (the first 300 characters of the answer) and `answer_truncated` | With the check (`build_check_fields` in `engines.py`)                     | The check row                                            | Never                                                                                                        |
| `own_domains_key`                                                                | With the check: a hash of the own domains the row was computed against    | The check row                                            | With the columns above                                                                                       |
| Brand catalog rows for newly cited domains                                       | After each run (`sync_brands_from_run` in `catalog.py`)                   | `posthog_aeo_brand`                                      | Never: the sync only inserts                                                                                 |
| Brand sentiment and its scored sentences                                         | On the AEO Temporal queue, after each run and from a backlog every 10 min | The check row                                            | The reconcile clears them when the own brands change; the run rescores them when `SENTIMENT_LABELER` changes |
| One row per brand an answer names, cites or retrieved                            | With the check (`write_check_brands` in `check_brands.py`)                | `posthog_aeo_check_brand`                                | That brand's name, aliases or domain change                                                                  |
| One row per keyword an answer's prompt, searches or text contains                | With the check (`write_check_keywords` in `check_keywords.py`)            | `posthog_aeo_check_keyword`                              | Never: a keyword's text cannot change                                                                        |
| Counts per run, day, engine, topic, branded side and brand                       | When a run ends (`rollup_run` in `run_stats.py`)                          | `posthog_aeo_run_stat`                                   | A pass changes the run's checks or brand rows, or the team's timezone changes                                |

A new keyword has no rows for the answers stored before it.
`enrich_aeo_check_keywords_task` matches its history right after it is added, the refresh starts the same pass for a keyword whose `history_matched_at` is null, and `backfill_aeo_check_keywords` does it on demand.
The pass saves each keyword's place after every page, so a pass that its task's time limit stops resumes there.
A check whose keyword write failed keeps a null `keywords_matched_at`, and the same pass writes its rows against the whole list.
The match runs in SQL with the expressions the report ran at read time, so the rows count what the report counted.

### Brand rows

Every catalog brand is found by the same identifiers, whatever its kind: its name, its aliases, the label of its domain (`example` for `example.co.uk`; a site on a subdomain such as `news.ycombinator.com` has none), the domain written in the text, and a URL on it.
A name matches as a whole phrase, case ignored, so `Yahoo!` matches in "Yahoo! Mail" and `acme` does not match in "acmes".
A name of one word of letters, such as `Plain`, matches only where the text writes it with a capital, so "plain text" does not name it.
A brand whose name or alias writes that word in lowercase, such as `fal.ai`, matches it in any case.
A cited or retrieved URL counts for the brand whose domain is its host or one the host sits under.

The runner writes the rows with the check, against the catalog of that moment.
`enrich_aeo_check_brands_task` brings them up to date:

- After every run, once the brand sync added the domains the run cited, it resolves the brands the sync added over the history, and the run's checks again.
- About a minute after a person adds a brand or changes a name or alias, it resolves that brand over the history. A brand whose `mentions_key` is not the hash of its identity waits for that pass. Kind and status only label the rows, so a relabel needs no pass.
  The pass reads only the checks whose text, cited hosts or retrieved URLs hold one of the brand's names or its domain, or that have a row for the brand already. It reads the history a bounded range at a time and saves its place after each page and each range, so a pass that its task's time limit stops resumes there, even before its first match.
- When the refresh finds a check without `brands_resolved_at` or a waiting brand, it starts the task instead of storing results. A backfill first gives every cited domain a catalog row, so each cited brand has an entity. `backfill_aeo_check_brands` does the same on demand.

A row is replaced, never added to, so a pass that runs twice writes the same rows.

### The reconcile

`recompute_own_citations` in `catalog.py` rewrites the settings-derived columns of every answered check whose `own_domains_key` is not the current one.
It runs about a minute after a person adds, relabels or ignores an own brand, and again at the end of every citation run.
A check that carries the current key is correct for the current own brands, so a read never has to ask.

### Run stats

`posthog_aeo_run_stat` holds one row per run, day in the team's timezone, engine, topic, branded side and brand.
The row without a brand counts the run's web-search checks: checks, failed, cited, mentioned, the own brand's ranking mentions, and the sum and count of the citation positions.
A row with a brand counts the answered checks that name or cite that brand.
A read sums these rows over the runs in its window, so it reads a few rows per run instead of every check and brand row.

The stats of a run are always computed from its fact rows by `run_id`.
`write_run_stats` deletes the run's rows and inserts fresh ones in one transaction, under a lock on the run's `posthog_aeo_run` row.
Nothing increments a counter per check, so a retried write never counts a check twice, and shards of a run never contend on one row.

- **The run's last step writes them.** `rollup_run` marks the run ended and writes its stats, after the runner writes the last check. It is a step of its own, so a parallel runner can call it once its last shard finishes. A call for a partial, retried or current run writes the same rows.
- **`posthog_aeo_run` is the queue.** The runner enters a run as it starts. A run waits for its stats while `stats_requested_at` is later than `stats_written_at`, or when its stats were counted in another timezone than the team's.
- **A pass that changes a run asks for its stats again**, with `request_run_stats` in the transaction that makes the change: the reconcile for the checks it rewrites, the brand passes for each page of checks they resolve, and a topic rename for the checks it relabels. The request commits or rolls back with the change, and a stats write that locks the run waits for it. A new writer of the checks or the brand rows needs the same call.
- **The stats pass writes what waits.** `write_aeo_run_stats_task` writes the waiting runs oldest first, one transaction each, so a pass that its time limit stops resumes with the next run. The refresh starts it, like the brand and keyword passes.
- **Past runs fill themselves.** When the oldest check's run is not in the queue, the first request or stats pass enters every run of the history in it. A request never enters a past run alone, so the oldest run in the queue means the whole history is in it.
- **A long run shows its checks before it ends.** The pending-pass sweep asks again for the stats of every run that has not ended, every 10 minutes. Without a live run, such a run was stopped before its last step, and the sweep marks it ended.

Sentiment is not counted here: the scorer writes it after the run, on its own queue.

The overview, the rankings and the movers read the stats when `run_stats.ready` says every run's stats are current:

- The overview sums its counts, its days, its engines and topics, and the branded split. Distinct prompts do not add up across runs, so one read of the window index counts them.
- The rankings sum the answers and each ranked brand's days. The target counts `own_mentioned`.
- The movers sum the answers of both windows.
- A read of the current prompts only, and every count per prompt, cited domain, page or search, still reads the checks and the fact rows. A run is a fine grain: per run, those keys hold almost as many rows as the fact rows they would replace.

**While a rewrite waits, a read counts the fact rows.**
Part of every response always comes from the fact rows, so stats that leave a run out, or count it as it was, would not add up with that part: a share of answers could pass 100%.
`ready` is false while a run is open, while any run waits for its stats (`stats_written_at` before `stats_requested_at`), and while stats were counted in another timezone than the team's.
The read is then as fast as before the stats existed, and the stored result still serves the page after the first read.

- After a normal run, reads fall back while the run is open, then from the brand pass's first page until the stats pass ends.
- The brand pass asks for each page's runs in the page's transaction, so a pass that stops part way loses no request. The stats pass that the pass's refresh starts then rewrites every run it touched.
- A topic rename and an own-domain change start the stats pass when they commit, so the rewrite does not wait for the sweep.

## Reads and the indexes that serve them

| Read                                                                          | Served by                                                                                                                                                                | Columns it may use                                                                                                                                             |
| ----------------------------------------------------------------------------- | ------------------------------------------------------------------------------------------------------------------------------------------------------------------------ | -------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| Summed counts over a window: checks, citations, mentions, failures, positions | `aeo_run_stat_checks_idx`                                                                                                                                                | `team_id`, `day`, `engine`, `topic`, `branded` and the counts                                                                                                  |
| A ranked brand's answers per day                                              | `aeo_run_stat_brand_idx`                                                                                                                                                 | `team_id`, `brand_id`, `day`, `engine`, `topic`, `branded`, `mentioned`                                                                                        |
| Counts over a window: checks, citations, mentions, failures, positions        | `aeo_check_window_cover_idx`                                                                                                                                             | `team_id`, `created_at`, `id`, `mode`, `engine`, `prompt_id`, `prompt_topic`, `check_failed`, `cited`, `names_brand`, `prompt_branded`, `target_best_position` |
| The latest check of each prompt and engine                                    | `aeo_check_latest_idx`                                                                                                                                                   | `team_id`, `prompt_id`, `engine`, `created_at`, `id`                                                                                                           |
| Cited domains and pages                                                       | `aeo_check_citation_window_idx`, joined to `aeo_check_window_cover_idx`                                                                                                  | `team_id`, `created_at`, `citation_check_id`, `host`, `domain`. A read that needs `url` loads the narrow citation rows                                         |
| Searches the engines ran                                                      | `aeo_check_search_window_idx`, joined to `aeo_check_window_cover_idx`                                                                                                    | `team_id`, `created_at`, `citation_check_id`, `query`                                                                                                          |
| One search's cited domains, related searches and prompts                      | `aeo_check_search_window_idx` for the checks that ran it, then the citation and search rows of those checks by their unique indexes, which lead with `citation_check_id` | `citation_check_id`, `domain`, `query`                                                                                                                         |

A count that stays inside its index's columns never reads the wide rows.
A count that names one more column reads every row in the window in full, and loses the whole benefit.

- `mention_filter` in `brand.py` reads `cited` and `names_brand` only, and `check_segment_filter` reads `prompt_branded` only.
  `test_set_level_reads_never_load_the_wide_columns` fails when the overview or the prompt list starts to read `answer_text`.
- Do not add `prompt_text`, `answer_text` or a JSON column to an index.
  Postgres refuses an index row above about 2.7 KB, a prompt can be 2,000 characters, and a refused index row fails the insert of the check.
- Check a new set-level query with `EXPLAIN (ANALYZE, BUFFERS)` on data of production shape.
  The plan must show an index-only scan with few buffers.
  A warm local database hides a wide read, because every page is already in memory.

## Stored results

The overview, the rankings and the movers are the same for every person who opens the page, and their inputs change a few times a day.
`stored_results.py` keeps their results, so a read is one cache lookup and no query on the checks.

- **A result is stored under a data version.** Every writer calls `bump_data_version_on_commit` after it changes what a read returns, and a read looks only under the current version, so it never gets a result from before a write.
- **A saved or deleted prompt, brand or engine setting bumps through signals** (`signals.py`). Checks have no receiver, because a delete receiver makes a team deletion load its whole check history. Every write to the checks is a bulk write, and the code that makes it bumps: the runner, the reconcile, the sentiment scorer and the fact backfill. So do the brand sync and the prompt import. A new bulk write needs its own bump.
- **The refresh fills old checks first.** When a check has no `prompt_branded` or no fact rows, the refresh task starts the reconcile, which fills both and starts the refresh again. A beat task looks for that work every 10 minutes, and for a brand or keyword pass whose enqueue failed, and starts it. A deploy that adds a stored value therefore needs no manual backfill. Lists of checks read `answer_snippet`, so the refresh and the beat also start `backfill_aeo_answer_snippets_task` for a check without one, beside the other passes rather than ahead of them. Until it gets there, a list reads the slice of that check's answer.
- **The views the page opens on are stored when the data changes.** `refresh_stored_results` computes the default window when the reconcile, the brand pass or the keyword pass finishes. A run starts all three when it ends. Nothing computes a view on a timer, so a team whose data did not change costs no recompute. A filtered view, and a default view older than its lifetime, is computed on its first read and stored for the next.
- **The version lives on the Redis primary**, and a failed bump never fails the write that made it.
- **A stored result lives 30 minutes.** A writer that forgets to bump can leave an old result in use for that long at most.
- **A result is stored per date range, under the days the range resolves to.** A relative range such as `-30d` resolves to new days each day in the project's timezone, so a new day is a new result. A request with no range and one that sends the default range read the same result.
- In a test, a bump waits for a commit that a `TestCase` never makes. Wrap the write in `captureOnCommitCallbacks(execute=True)` when the test reads again after it.

The stored result does not replace fast queries: the refresh runs them after each change, and a read runs them when no result is stored.
The run stats do not replace the stored result either: the cited domains, pages and searches still count the fact rows, and on the largest projects those reads take most of a second.

## Adding a metric

1. Decide which kind of value it is: a fact about the answer, a value derived from settings, or a classification.
2. Store a fact when the check is written. Add it to the reconcile as well when it depends on settings.
3. Backfill the existing checks in the background, and keep the old read until the backfill is complete.
4. Read the stored value, from an index that holds every column the read needs.
5. Work that asks a model runs on the Temporal queue, apart from the reconcile, so a settings change never waits for a model.

## Planned read model

Partly built. This section records the direction, so the remaining slow reads move the same way.

Three narrow tables hold facts about each answer, written once and joined to the brand catalog at read time.
Each row copies `team_id` and `created_at` from its check, so a read finds the rows of a window in the table's own index.
A read that narrows by engine, topic or the branded split joins them to `aeo_check_window_cover_idx`, which holds those columns.

The cited URL, search, brand and keyword rows are built.
The overview and the rankings read the cited URL and search rows; the rankings, their head-to-head, the competitor suggestions and the keyword report read the brand rows; the keyword report reads the keyword rows.
The head-to-head pairs an own brand row with a competitor row of the same check and compares their `first_position`, so it never loads the answer text.
The reconcile after a run writes the fact rows once for checks recorded before the rows existed, and `backfill_aeo_check_facts` does the same on demand.
Until then such a check counts no citations and no searches.

| Table          | One row per                                          | Written        | Replaces                                               |
| -------------- | ---------------------------------------------------- | -------------- | ------------------------------------------------------ |
| Cited URLs     | Check and cited URL                                  | With the check | Unpacking `cited_urls` and `top_cited_domains` at read |
| Search queries | Check and normalized search query                    | With the check | Unpacking and normalizing `search_queries` at read     |
| Brands         | Check and catalog brand it names, cites or retrieved | With the check | Matching each brand's pattern against the answer text  |
| Keywords       | Check and keyword it contains                        | With the check | Scanning each answer's text for every keyword at read  |

- A brand row only resolves the catalog's brands, so a company the catalog does not have is not counted until the brand sync or a person adds it, and then its pass fills its history.
- A change to the parser reprocesses every answer: clear `brands_resolved_at` and let the refresh start the backfill.
