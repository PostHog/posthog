# Self-hosting or building your own

> **A calculator tool runs this comparison for you.**
> Call `posthog:billing-self-build-cost-get` when it is available.
> It runs the cost model below on the organization's actual usage, bill, and price tiers. You can use the tool or run the calculations yourself.
> It returns the build or self-host cost per line item, the current PostHog cost, the saving from each cost reduction, the break-even headcount, and whether each input came from the user, the organization, or a default.
> It holds build time and headcount at the middle of their ranges, and gives each cost and headcount at both ends of the engineer cost range, as `min_location_salary` and `max_location_salary`.
> Pass what the user tells you and leave the rest out.
> PostHog records the inputs and results of each estimate to improve the model.
> To build one product and keep the others on PostHog, pass `products_replaced`.
> To move only part of the events, pass `events_share_replaced`.
> Ask whether the build needs person processing, and pass `person_processing`.
> Left out, it follows the bill: identified events cost twice the compute of anonymous ones, and the PostHog side keeps the identified events line.
> Twice is a planning figure. When the team has its own, pass it as `person_processing_compute_factor`.
> With `person_processing: false`, both sides leave persons out.
> The tool does not price the engineering to build person processing.
> Ask the team for their figures and pass `person_processing_extra_fte` and `person_processing_extra_build_months`, or tell the user the build cost is too low.
> On an annual plan the bill shows usage before the prepaid credit discount, and the caveats say so.
> Ask the user for the discount and pass it as `prepaid_credit_discount`.
> Use the rest of this page to explain the result, and for anything the tool does not cover.

Read this when the user asks what an event, recording, or feature flag request costs them, what the price covers,
or what it would take to self-host PostHog or build their own analytics pipeline (often on ClickHouse), session replay, or feature flags to lower their bill.

The goal is a like-for-like comparison the user can trust, not a sales pitch.
Building is sometimes the right call, and the docs say so.
If their numbers favor building or self-hosting, say that.

Keep the options apart:

- **Self-hosting** runs the same PostHog code on their own infrastructure.
- **Building** replaces PostHog with a system they design, run, and staff.
- **A warehouse they already run** gets the events, and they query them with their BI tool.
  See "If they already run a warehouse and BI tool" below.

Cover self-hosting only when the user asks about it.
If they ask only about building, compare building with staying on cloud, and do not offer self-hosting as another option.

Find out first which product the user wants to replace.
The workflow is the same for each product, but the live page, the bill lines, and the defaults differ.
For session replay and feature flags, also follow "Session replay and feature flags" below.
For any other product, follow "Products without a page" below.

Compare against a production setup, not a demo.
A weekend build that ships events straight into ClickHouse is cheap to run, but the user would not rely on it for decisions.

## Workflow

1. **Get their real numbers.**
   Call `posthog:billing-spend-get` and `posthog:billing-usage-get` for the last three months with `breakdowns: ["type"]`.
   If a billing tool says the user does not have billing access, or that the API key or token is limited to specific projects, do not call the billing tools again in this conversation.
   Ask the user once for the monthly volume and spend of the product they want to replace.
   Someone with billing access, such as an organization owner, can see both on the Billing page in organization settings.
   Then continue with their numbers, and say the numbers are theirs, not measured.

   Note which products drive spend and how much of the event volume is identified.
   The bill lines are events, identified events, and group analytics for analytics, recordings and mobile recordings for session replay, and feature flag requests for feature flags.
   A build that replaces one product leaves the others on the bill.
   If they are inside the free tier for that product, it costs them nothing, so say that first.

   If the user only asks what an event, recording, or flag request costs them, answer that first.
   Give the average from their bill (spend ÷ volume for that line) and the rate of their current tier from the pricing page, and say which is which.
   The average includes the free allowance and every tier they passed, and it mixes lines if their figure covers more than one, such as web and mobile recordings.
   The tier rate is what the next one costs.
   Then offer the comparison.

2. **Look for waste before comparing.**
   If one project, event, or usage type drives most of the spend, follow the reduction path in `SKILL.md`.
   Cutting autocapture noise, extra `identify()` calls, or stale flag traffic can close the gap on its own.
3. **Read the live pages.**
   Do not quote prices, retention, limits, or support terms from memory.
   - [What you actually get when you pay for an event](https://posthog.com/docs/billing/what-you-pay-for-per-event.md):
     what the price covers, the build-it-yourself table, costs that arrive later, the ledger, and when building is the right call.
   - [What you actually get when you pay for a session recording](https://posthog.com/docs/billing/what-you-pay-for-per-recording.md)
     and [What you actually get when you pay for a feature flag](https://posthog.com/docs/billing/what-you-pay-for-per-feature-flag.md):
     the same sections for those products, and how to lower the bill for each.
   - [Self-host PostHog](https://posthog.com/docs/self-host.md) and its support disclaimer, for the self-hosting option.
   - [Pricing](https://posthog.com/pricing) and the product's cutting-costs page for current rates and reductions.
   - [ClickHouse Cloud pricing](https://clickhouse.com/pricing) when they would build on ClickHouse Cloud.
4. **Fill in the ledger with the user.**
   Use their volume and spend from step 1 and the inputs the product's page lists.
   Ask for what only they know: what an engineer costs and where the engineers are based (see "Engineer cost"), on-call, the retention they need, and infrastructure they already run.
   Where they don't know, use the defaults below.
   Compare month 1 with month 36, not only the first build.
5. **Work out the break-even headcount.**
   Follow "Break-even headcount" below and lead the comparison with it.
   It uses their bill, so it holds even if they disagree with the staffing defaults.
6. **Give a verdict for staying on cloud with reductions, and for each option the user asked about**: self-host PostHog or build their own.
   Name which "when building is the right call" criteria they meet, if any, and which costs the ledger could not price.

## Break-even headcount

Show the user how few engineers the alternative must need before it saves money.
Then ask whether they can run it on fewer.
This puts the staffing question to the user instead of asking them to trust a table.

```text
break-even FTE = (monthly spend the alternative replaces - monthly infrastructure - one-off cost / 36) / monthly engineer cost
```

- **Spend the alternative replaces** comes from their bill in step 1.
  Count only the products the build or self-host would replace.
  Use what they pay, including any discount, not list prices.
  If they would move only part of the events, count how much the bill drops, not that share of it.
  The events that stay keep the free allowance and the most expensive tiers, so moving 60% of events saves less than 60% of the line.
- **Person profiles are their own decision.**
  Identified events and group analytics appear as separate lines on the bill.
  They pay for person processing: merging anonymous and identified users, and keeping person and group properties up to date.
  This is the most expensive part of an analytics pipeline to run and the hardest part to rebuild, and builds that look cheap usually skip it.
  Run the comparison two ways, for self-hosting and for building, and keep them apart:
  - **With person profiles:** count the events, identified events, and group analytics lines.
    For both options, infrastructure costs more, because this processing runs on every event that comes in (see "Infrastructure").
    For building, the build must merge identities and keep profiles, which is the hardest part of an ingestion pipeline to get right.
    There is no default for the extra headcount and build time, so ask the team, and say the build costs more than the result when they have no figure.
    For self-hosting, the headcount does not change, because PostHog's code already does identity merging.
  - **Without person profiles:** count only the events line.
    Say what they give up: per-user funnels and retention, cohorts, and joining anonymous activity to logged-in users.
    Then compare against PostHog with person processing turned off for the events that don't need it, which often closes most of the gap without building anything.
- Do not quote what person processing costs PostHog to run.
  Explain why it is expensive from what it does, not from internal numbers.
- **Infrastructure** is their own estimate.
  For events, if they have none, use the default in "Infrastructure".
  Other products have no infrastructure default, so if the user has no figure, leave infrastructure out and say so next to the result.
  Without it, the alternative looks cheaper than it is, so the break-even headcount is too high, and the real one is lower.
- **One-off cost** is the build or self-host work from the product's defaults, plus the migration work under "Other things to weigh".
  Spread over 36 months, the events build default alone takes up 0.17-0.33 FTE, so leaving it out can flip the verdict.
  AI coding tools can make the build faster, but they do not run, fix, or upgrade the system after it is live.
  If the user expects a fast build, also work out the break-even with the one-off cost at zero.
  If the alternative still cannot win, the build cost does not change the answer, because the ongoing headcount decides it.
- **Engineer cost** is their own figure, or the default for their location in "Engineer cost".

How to read the result:

- Zero or negative: infrastructure and the spread one-off cost alone cost more than the bill.
  Say plainly that the alternative cannot win on cost, and stop the cost comparison there.
- The user gave their own staffing estimate: compare it with the break-even headcount directly.
  If their estimate is below the break-even headcount, the alternative can win on cost.
  Do not apply the ownership floor or the staffing defaults to their estimate.
- Otherwise, compare the break-even headcount with the product's staffing defaults.
  Compare the self-host break-even with the self-host column, and the build break-even with the build column:
  - Below the ownership floor: the alternative cannot win on cost in practice.
  - Above the staffing default for their volume: the alternative can win on cost.
  - In between: the answer depends on their team.
    Say how far the break-even is below the default, for example 0.7 FTE against a default of 2.
    Ask who would own it and how much of their week it would take.
- When an input is a range, lead with the middle and work out both ends too.
  If the two ends give different verdicts, show both, and say the answer depends on where they land in the range.

When the alternative can win on cost, say so, then check "Other things to weigh" before the verdict.

Show the working, so the user can change any input and see the result move.

## Defaults for the ledger

Use these only when the user can't give their own numbers.
They are rough planning figures for a production setup, not quotes.

The "Staffing", "One-off build cost", "Who the engineers are", and "Infrastructure" sections are for an events pipeline only.
"Engineer cost" and the 0.2 FTE ownership floor apply to every product.
Session replay and feature flag builds have their own floors, in "Session replay defaults" and "Feature flags defaults".

### Staffing

Headcount is the ongoing run-rate after the build, and includes on-call and incident time.
These figures are planning judgements, not benchmarks.
Tell the user that, and use them to check the break-even headcount, not to replace it.

| Events per month | Self-host PostHog (FTE) | Build your own (FTE) |
| ---------------- | ----------------------- | -------------------- |
| 10M              | Ownership floor         | Ownership floor      |
| 100M             | 0.5                     | 1                    |
| 1B               | 1                       | 2                    |
| 10B              | 2 or more               | 4 or more            |

- **Ownership floor.**
  A system people rely on for decisions needs at least two engineers who know it, so one can be away.
  Use 0.2 FTE in total (two engineers at about 10% each) as the lowest default at any volume.
  At 10M events the pipeline itself is small, so the floor is the cost, not the volume.
- Between rows, headcount roughly doubles for every 10x in volume.
- Building needs about twice the self-host headcount.
  The team owns everything PostHog's code would otherwise do: capture, queueing, identity merging, the query layer, and exports.
- Treat the self-host figures as a minimum.
  Self-hosting PostHog beyond the hobby deploy is unsupported, so upgrades and incidents have no vendor to call.
- Treat the 10B row as a minimum.
  Teams at that volume often already have a data platform team, which changes the comparison (see "Who the engineers are").

### One-off build cost

The staffing table starts after the system is live.
Add the work to get there:

- **Build your own:** use two engineers for three to six months as the default (6-12 engineer-months).
  That is $125,000 to $250,000 at the US default engineer cost.
  This covers a production pipeline and the first set of queries, not a product analytics UI.
- **Self-host PostHog:** use one engineer for one to two months as the default (1-2 engineer-months).
- Add the migration work listed under "Other things to weigh" to either option.

Price engineer-months at their engineer cost.
Show the one-off cost in full when you compare month 1.

### Who the engineers are

The headcount above assumes engineers who have already run these in production:

- ClickHouse, or another real-time analytics database such as Druid or Pinot: schema and sorting-key design, merges and mutations, upgrades checked against existing queries, backups that have been restored at least once, and capacity planning.
- Kafka, or an equivalent durable queue: partitioning, consumer lag, retention, and replaying after an outage.

If the team doesn't have that experience, say so.
Add hiring or ramp-up time, and expect the first year to need more than the table shows.
If they already run ClickHouse and Kafka for something else, the extra headcount can be lower, which is one of the "right call" criteria.

### Engineer cost

Ask the user what one engineer costs them per year, all in, and where the engineers are based.
Use their number when they give one.

All in means everything the company pays for the engineer, not only salary:

- Salary, bonus, and equity.
- Employer payroll taxes and social contributions, such as US FICA, UK employer National Insurance, or social security in much of Europe.
- Health insurance, pension or retirement contributions, and other benefits.
- Equipment, software, office or remote costs, recruiting fees, and a share of management time.

All in is often 1.2-1.5x base salary, and higher where employer contributions are high.
For contractors, use the full rate they pay, including any agency fee.

If they don't know, use the default for where the engineers are based.
These are rough planning judgements for a senior infrastructure engineer, not salary data:

| Where the engineers are based | All in per year (USD) |
| ----------------------------- | --------------------- |
| United States                 | $250,000              |
| Canada, UK, Australia         | $150,000 - $200,000   |
| Western and Northern Europe   | $130,000 - $180,000   |
| Eastern Europe, Latin America | $85,000 - $130,000    |
| India, Southeast Asia         | $40,000 - $80,000     |

- If the location is not in the table, use the closest match and say so.
- If they don't say where the engineers are based, use the US default, say so, and ask where the engineers are.
- If they would hire, use the cost where they would hire, not where the current team is.
- Label the figure as a default and ask them to replace it with their own.

### Infrastructure

Labor is usually 75-95% of the total, so a rough infrastructure figure is fine.
Check current rates on the provider's pricing page before quoting.

- **Compute drives the bill.**
  Storage on ClickHouse Cloud is cheap because data sits compressed in object storage.
- **A production build costs about 2-3x a bare-bones one.**
  The extra pays for a durable queue, separate compute for queries so dashboards can't slow ingest, a staging copy, and headroom for traffic spikes.
- **Rough monthly figures for a production build on ClickHouse Cloud**, including a managed queue:
  about $600 at 10M events, $1,400 at 100M, $4,000 at 1B, and $15,000 at 10B.
- **Self-hosting PostHog** runs ClickHouse, Kafka, ZooKeeper, Postgres, Redis, object storage, and the app.
  The hobby deploy runs everything on one VM with no replication.
  At production volumes those components need separate, replicated machines, so expect costs in the same range as a production build.
- **These figures assume anonymous events, with no person processing.**
  This applies to self-hosting and building.
  When the comparison includes person profiles, assume an identified event needs twice the compute of an anonymous one.
  This is a planning figure, not a measurement, so say so, and use the user's own estimate when they have one.

## Session replay and feature flags

The workflow, the break-even headcount, and "Engineer cost" apply to these products too.
Each has its own staffing, one-off build, and floor defaults below.
Do not use the events figures for them.

For both products:

- Fill in the ledger from that product's page, with the user.
- Where the user has no estimate for headcount or one-off cost, use the product's defaults, and label them as defaults.
- **Neither product has an infrastructure default.**
  If the user has no figure, leave infrastructure out, as "Break-even headcount" says.
  Tell the user that the defaults then count people only, so the cost of the build is too low and the break-even headcount is too high.
- Read the result as "How to read the result" says, with the product's table and floor in place of the events staffing table.
- For a volume between two in the table, use the nearer one and say so.
  Above the largest, use its figures as a minimum and say so.
- If the user asks about self-hosting PostHog to replace only this product, say that it still means running the whole PostHog stack.
  Ask whether the rest of their bill would move too.

### Session replay

- The bill lines are recordings and mobile recordings, with separate rates and free tiers.
- Recording is the easy part, and the page says storage is often the smallest line in the ledger.
  The cost is the rest of the system the page describes: a recorder that doesn't slow the product down, masking on the device, ingest that doesn't lose data, retention, a player, and search.
- A build loses the links from a recording to the events, errors, and people in PostHog.
  Ask whether the team uses them.
- Before comparing, check the page's "How to lower your PostHog bill" section: sampling, a minimum duration, triggers, and retention.
- If the user says recordings can't leave their infrastructure, check first whether masking meets their policy, as the page says.
- If the user asks about forking PostHog's player: it is MIT licensed, but the part that moves to another stack is rrweb, which is already open source.
  It saves about 1-2 engineer-months and adds maintenance.

#### Session replay defaults

These figures come from the Replay team.
They are planning judgements reasoned from how replay is built, not measured.
They cover web recordings for an internal tool, not a product sold to others, and the one-off build figures assume no AI coding tools.
Tell the user that.

Ask first which search the team needs, because it decides the build cost:

- **Two-step search:** another analytics tool finds the sessions, and the build only stores, looks up, and plays recordings.
  The recorder must use the same session ID as the analytics tool, and that analytics bill stays.
  It is a lookup tool, so a team that browses recordings to explore will stop using it.
- **Native search:** filtering on events, person properties, and cohorts inside the replay tool.
  It needs a session index and a query planner, and each new filter type adds indexing and query work, so this work does not stop.

| Recordings per month | Self-host PostHog (FTE) | Build, two-step search (FTE) | Build, native search (FTE) |
| -------------------- | ----------------------- | ---------------------------- | -------------------------- |
| 100k                 | Ownership floor         | Ownership floor              | Ownership floor            |
| 1M                   | 0.5-1                   | 1-2                          | 2-3                        |
| 10M                  | 1-1.5                   | About 2                      | 3-6                        |

- **Ownership floor for a replay build:** 0.5 FTE.
  A build has six parts, each needing an owner: the recorder, ingest, storage, the player, finding recordings, and the platform.
  At 100k recordings the volume no longer drives the number, so every option sits at its floor.
  Self-hosting PostHog keeps the 0.2 FTE floor, and its column is a minimum, as for events.
- **Why the build figures grow slowly with volume.**
  Ingest, storage, and the platform grow with the number of recordings.
  The recorder and the player grow with how complex the site is instead.
  PostHog's recorder has to work on every site, but a team that records only its own site can leave out much of that work.
  Above 10M recordings, ingest, storage, and the platform keep growing, so the real headcount is higher than the 10M row.
- **One-off cost:** 1-2 engineer-months to self-host PostHog, 8-16 for a build with two-step search, and 15-28 for a build with native search.
  The build figures are the top of the range, so also work out the result with the one-off cost at zero.
- **Mobile is a separate build.**
  iOS and Android need their own recorders, because rrweb only records the browser, and the player is different.
  A recorder or masking bug waits for app store review before a fix reaches users.
  Add 4-8 engineer-months and 0.3-0.5 FTE for each mobile platform, on top of the floor or the table figure, and ask early whether they need mobile.
  These mobile figures are the weakest in this section.
- If the user asks about self-hosting, say that at these figures a replay build needs more headcount than self-hosting PostHog at every volume.

### Feature flags

- The bill line is feature flag requests.
  A request is one call to the `/flags` endpoint, however many flags it returns.
  `$feature_flag_called` events are not flag requests.
- Experiments bill as flag requests, and a flag build has to replace them too.
  Ask whether the team runs experiments.
- Targeting reads person and group properties and cohorts.
  A build needs its own copy of that user data, kept current.
- Flag checks sit in the path of every page load.
  A build has to answer fast where the users are and keep the product working when the flag service fails.
- Before comparing, check the reductions on the page and on the feature flags cutting-costs page: local evaluation on servers, a shared cache across instances, bootstrapping, and fewer client-side requests.
  Local evaluation billing depends on the SDK version, the poll interval, and checks that fall back to a `/flags` request.
  Read it on the page, and do not quote it from memory.
- If the user says flag checks can't leave their infrastructure, check first whether local evaluation meets their policy, as the page says.

#### Feature flags defaults

These figures come from the Feature Flags team.
They are planning judgements, not measured, and the stored-data row and the 1B column are the least certain.
Tell the user that.

Ask first what the team needs from flags, because each row adds work to the rows above it:

| What the team needs                                                                                                 | 10M requests (FTE) | 100M (FTE) | 1B (FTE) | One-off build (engineer-months) |
| ------------------------------------------------------------------------------------------------------------------- | ------------------ | ---------- | -------- | ------------------------------- |
| Toggles, rollouts, and targeting on properties the caller sends: a flag service, a cache, an admin UI, and 2-3 SDKs | 0.5                | 0.75       | 2-3      | 4-6                             |
| Add stored person and group properties and static cohorts, with a copy of user data kept in sync                    | +0.25-0.5          | +0.5       | +1       | +3-5                            |
| Add flag call events for analysis                                                                                   | +0-0.05            | +0.1-0.2   | +0.5-1   | +1-2                            |

- Add up the rows the team needs.
  For example, toggles with stored properties at 100M requests a month is 1.25 FTE and 7-11 engineer-months.
- FTE is the ongoing headcount after the build, including on-call.
  0.25 FTE is about one day a week of one engineer.
- The table has no self-host figures.
  If the user asks about self-hosting PostHog for flags, read the result as "Products without a page" says.
- **Ownership floor for a flag build:** 0.5 FTE, the first row at 10M requests.
  The service needs the same parts at any volume, so use it below 10M too.
- At 1B requests, the first row means sharded Postgres, Redis clusters, Kubernetes, and a real on-call rotation.
- **Behavioral cohorts**, targeting on what users did, do not grow with flag requests.
  They need event ingestion and a query engine, which is a small analytics product.
  Price their headcount and build from the events defaults at the team's event volume, and add them.
- The build figures are probably too low, each extra SDK adds to them, and experiments add more.
- **Reliability.** A flag service must be more reliable than the product that uses it, because the two availabilities multiply.
  A 99.9% flag service takes a 99.9% product down to about 99.8%.
  These figures assume about 99.9%.
  If the team needs 99.99%, that usually means a staffed 24/7 on-call rotation of 5-6 people, not all of them full time on flags.
  Say so.

## Products without a page

Only events, session replay, and feature flags have a "What you actually get when you pay for…" page.
For any other product, such as error tracking, logs, LLM analytics, or PostHog's data warehouse, tell the user there is no page like these for that product yet.

- Read the pricing page, and the product's cutting-costs page if it has one, and look for waste first.
- Ask the user for infrastructure, headcount, and one-off build cost, and label each one as their estimate.
- Work out the break-even headcount with their estimates and "Engineer cost".
- If they have no infrastructure or one-off build figure, leave it out, and say that the result is then the most headcount the alternative can afford, so the real figure is lower.
- If they gave a staffing estimate, read the result as "How to read the result" says.
  Otherwise, there is no staffing default, so below the 0.2 FTE ownership floor the alternative cannot win on cost in practice.
  Above it, the answer depends on their team, so ask who would own it and how much of their week it would take.
- If the user means sending events to a warehouse they already run, follow "If they already run a warehouse and BI tool" instead.

## Other things to weigh

These change the verdict and are easy to miss:

- **Migration cost.**
  Count the one-off work: re-instrumenting or redirecting SDKs, rebuilding the dashboards and insights people use, backfilling history, and running both systems side by side until the numbers match.
- **Who asks for features next.**
  Once the pipeline exists, other teams will ask for funnels, retention, cohorts, exports, and access control.
  Each one adds to the headcount.
- **People leaving.**
  Ask what happens when the engineer who built it leaves.
- **What the engineers would otherwise build.**
  The engineer cost default is what the team pays, not what the team loses.
  Ask what those engineers would ship instead.
  If no one is free and they would hire, add hiring time.
  If the team has spare capacity, the real cost is lower than the default, so say that too.

### If they already run a warehouse and BI tool

Many teams that ask about building mean this: send events to a warehouse they already run, such as Snowflake or BigQuery, and query them with their BI tool.
Treat it as its own option, because the staffing table does not fit it.

- The extra headcount is much lower than the table, because the warehouse, the pipelines, and the on-call rotation already exist.
  Ask for their own estimate instead of using the staffing defaults.
- It replaces event storage and SQL over events.
  It does not replace funnels, retention, cohorts, identity merging, session replay, feature flags, or experiments.
  Ask which of those the team uses today, because each one either stays on the PostHog bill or has to be rebuilt.
- Add the warehouse compute for event-level queries to the infrastructure line.
  Check the provider's pricing page, and do not quote it from memory.
- If the team only needs SQL over events, this is often the right call.
  Say so.

## Rules

- Use the public pages, the user's own billing data, and the defaults in this file.
  Label each default as a default and replace it with the user's number when they give one.
- Do not estimate PostHog's infrastructure costs, margins, or internal numbers.
- Do not make up staffing, one-off build cost, or infrastructure figures that this file does not give.
  Ask the user, and label what they give you.
- Separate measured numbers (their billing data) from estimates (their ledger inputs and the defaults).
- Lead with the break-even headcount, which rests on their bill, before any staffing default.
- When a result leaves out infrastructure, say so next to the number, and say that the real break-even headcount is lower.
- Say where the numbers favor building, self-hosting, or the warehouse option that the user asked about, including when the result is close.
- If billing tools are unavailable, still read the pages and build the ledger from the volumes the user gives you,
  and say the numbers are theirs, not measured.
