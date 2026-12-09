# hog

## 1.2.1 — 2026-12-08

### Patch changes

- [265055651e9](https://github.com/PostHog/posthog/commit/265055651e9b0434a96b9b263fdb71a19ddfb89b) `hog error-tracking` now takes the release version from git only when the current branch points to a commit ID. When `.git/HEAD` names a malformed branch, a git file it reads, such as `.git/HEAD` or a branch file, links outside the git folder, or the branch doesn't point to a commit ID, the command fails with `git_failed` and asks you to pass `--release-name` and `--release-version`. — Thanks @vdekrijger!

## 1.2.0 — 2026-12-08

### Minor changes

- [14f333c07df](https://github.com/PostHog/posthog/commit/14f333c07dfbf86fd38438a45cc7a1246d5a9ffb) `hog error-tracking bundle` and `process` take `--mapping` for an obfuscated JVM build, and put its ProGuard or R8 mapping into the bundle with the sources, so PostHog deobfuscates each frame before it shows its code. A mapping larger than the 512 MB PostHog reads fails the command. — Thanks @ablaszkiewicz!

### Patch changes

- [0b739641586](https://github.com/PostHog/posthog/commit/0b739641586ce817f32d5c906fe26e8e86b9dd4b) `hog setup --products` now takes `ai-observability` instead of `llm-analytics` and `warehouse` instead of `data-warehouse`. — Thanks @rafaeelaudibert!
- [61475593d88](https://github.com/PostHog/posthog/commit/61475593d88ec115c91e934eb3c7590cb24e08a3) feat(tasks): read run logs in the mcp tool through log_entries — Thanks @jonathanlab!
- Changes built into hog since v1.1.1, from these pull requests:

  - [#144913](https://github.com/PostHog/posthog/pull/144913) feat(product-tours): remove the product tours API and scope
  - [#148310](https://github.com/PostHog/posthog/pull/148310) feat(error-tracking): create question tag rules through the api
  - [#121559](https://github.com/PostHog/posthog/pull/121559) feat(billing): add mcp tools for the project billing routes
  - [#146455](https://github.com/PostHog/posthog/pull/146455) feat(cohorts): let agents join the realtime cohorts beta through mcp
  - [#143993](https://github.com/PostHog/posthog/pull/143993) feat(aeo): show each competitor's head-to-head in the rankings brands table
  - [#147593](https://github.com/PostHog/posthog/pull/147593) feat(signals): quill inbox list, report page and triage behind today-rail-nav
  - [#148317](https://github.com/PostHog/posthog/pull/148317) perf(signals): default inbox report search to the last 30 days
  - [#146216](https://github.com/PostHog/posthog/pull/146216) feat(autoresearch): apply supported verdicts to pipeline research mode
  - [#145055](https://github.com/PostHog/posthog/pull/145055) feat(aeo): remove claude no-search, offer only web search in settings
  - [#148666](https://github.com/PostHog/posthog/pull/148666) feat(aeo): enable read-only ai visibility mcp tools
  - [#148785](https://github.com/PostHog/posthog/pull/148785) chore(signals): fold prioritizing-my-inbox into the inbox-exploration skill
  - [#148810](https://github.com/PostHog/posthog/pull/148810) fix(signals): say a scout can go over its spend limit by one run
  - [#148804](https://github.com/PostHog/posthog/pull/148804) fix(mcp): lead with the refusal reason when a scout run gets a 429
  - [#148805](https://github.com/PostHog/posthog/pull/148805) feat(mcp): show spend limit state in scout-config-list
  - [#143719](https://github.com/PostHog/posthog/pull/143719) feat(marketing-analytics): recommend fixing search campaign default settings
  - [#149097](https://github.com/PostHog/posthog/pull/149097) fix(mcp): let the prompt list tool page past the first 100 prompts
  - [#148386](https://github.com/PostHog/posthog/pull/148386) feat(dashboards): make the today primary dashboard a per-user choice
  - [#148831](https://github.com/PostHog/posthog/pull/148831) fix(mcp): keep retries for a coded 429 that is not a known refusal
  - [#149171](https://github.com/PostHog/posthog/pull/149171) fix(workflows): refuse a test run without globals.event with a validation error
  - [#148911](https://github.com/PostHog/posthog/pull/148911) fix(visual-review): name stale approvals and block a finalize that cannot pass
  - [#148166](https://github.com/PostHog/posthog/pull/148166) fix(mcp): list events older than 30 days in read-data-schema
  - [#149192](https://github.com/PostHog/posthog/pull/149192) refactor(replay-vision): retry observations in place and share workflow plumbing
  - [#148459](https://github.com/PostHog/posthog/pull/148459) fix(flags): stop the failures agents hit in four flag and cohort tools
  - [#149440](https://github.com/PostHog/posthog/pull/149440) feat(workflows): add the ab-testing-workflows agent skill
  - [#148498](https://github.com/PostHog/posthog/pull/148498) feat(billing): add self-build cost estimate mcp tool
  - [#149417](https://github.com/PostHog/posthog/pull/149417) feat(autoresearch): expose a training cap update through MCP
  - [#149030](https://github.com/PostHog/posthog/pull/149030) feat(file-system): rank the items people come back to
  - [#149394](https://github.com/PostHog/posthog/pull/149394) feat(replay-vision): typed api contract and one-step renames
  - [#148847](https://github.com/PostHog/posthog/pull/148847) fix(aeo): count overview cited sites by registrable domain
  - [#149201](https://github.com/PostHog/posthog/pull/149201) feat(signals): expose report relationships in inbox list and retrieve
  - [#149540](https://github.com/PostHog/posthog/pull/149540) feat(signals): add a scout-written report brief
  - [#144504](https://github.com/PostHog/posthog/pull/144504) feat(marketing-analytics): recommend fixing weak responsive search ads
  - [#149567](https://github.com/PostHog/posthog/pull/149567) fix(cdp): refuse a test invocation of a type the worker can't test
  - [#149075](https://github.com/PostHog/posthog/pull/149075) fix(metrics): accept attribute as an alias for key in attribute values tool
  - [#149074](https://github.com/PostHog/posthog/pull/149074) feat(metrics): hint when the step is wider than the promql range

- [000bc957e77](https://github.com/PostHog/posthog/commit/000bc957e777b5b164e2ddd50e08717754a6fab6) feat(aio): show tool failure rates and unknown tools called on tools tab — Thanks @DanielVisca!
- [d86609f52a1](https://github.com/PostHog/posthog/commit/d86609f52a1c0a85677060148c755f13b683b363) When hog can't write its lock file or read or save your login while it renews it, for example in a sandbox that blocks hog's folder, the command now fails with `lock_unwritable`, `login_unreadable` or `login_not_saved` and a hint that names the folder. Before, it failed with `internal_error` and no hint. — Thanks @rafaeelaudibert!
- [076795b98f5](https://github.com/PostHog/posthog/commit/076795b98f59d03aa017cc47dc2216af922ff7c2) feat(logs): store new logs alert destinations as rows only — Thanks @jzhu13!
- [b62589deb0b](https://github.com/PostHog/posthog/commit/b62589deb0b03058aaefa932c7e29b7e69869001) What hog prints does not change. The PostHog MCP code that hog includes now records which project a confirmed email send went to, for a notice that the PostHog MCP server shows after a test send. The notice is behind a PostHog feature flag and is off for now. — Thanks @Silthus!
- [c9d74fe96da](https://github.com/PostHog/posthog/commit/c9d74fe96da486b2214bdb04f404d4bf9b506407) `hog skills` lists a renamed PostHog setup skill once and still reads it by its former name. — Thanks @rafaeelaudibert!
- [931f60edfd7](https://github.com/PostHog/posthog/commit/931f60edfd7c2a9e9fb05876773113202b441b35) `hog error-tracking upload` and `process` now take `--source-root <folder>` with `--include-source`, as posthog-cli does, to bundle only the source files inside that folder. hog's port of `--include-source` had left the option out. For Flutter `.symbols` files, pass your app's `lib` folder so the Flutter SDK's sources stay out. — Thanks @rafaeelaudibert!

## 1.1.1 — 2026-12-04

### Patch changes

- [bc32f398ef3](https://github.com/PostHog/posthog/commit/bc32f398ef3dbce0295852a63838253bf7dd1a9a) `hog error-tracking upload` and `process` now skip a JavaScript bundle without a sourcemap when you pass it as a path or on stdin, and list it as skipped, as they do in a folder. Before, the whole upload stopped with `unknown_artifact`, which broke uploads from the posthog-js bundler plugins. — Thanks @posthog[bot]!
- Changes built into hog since v1.1.0, from these pull requests:

  - [#147349](https://github.com/PostHog/posthog/pull/147349) perf(frontend): cut production build memory and time
  - [#145885](https://github.com/PostHog/posthog/pull/145885) feat(mcp): add a get-started tool for projects with no events
  - [#146002](https://github.com/PostHog/posthog/pull/146002) feat(mcp): add a card arm to the get-started experiment
  - [#147648](https://github.com/PostHog/posthog/pull/147648) chore(aeo): remove the exa and perplexity engines
  - [#147456](https://github.com/PostHog/posthog/pull/147456) feat(experiments): expose the completed window setting to mcp agents
  - [#143617](https://github.com/PostHog/posthog/pull/143617) feat(marketing-analytics): recommend fixing google ads conversion mismatch
  - [#146160](https://github.com/PostHog/posthog/pull/146160) feat(skills): add customer skills for actions and conversion goals
  - [#147957](https://github.com/PostHog/posthog/pull/147957) chore(deps): Update @posthog/mcp to 1.12.0
  - [#146570](https://github.com/PostHog/posthog/pull/146570) feat(experiments): flag significant secondary metrics that chance can explain
  - [#147397](https://github.com/PostHog/posthog/pull/147397) feat(error-tracking): expose platform alerts through mcp
  - [#147845](https://github.com/PostHog/posthog/pull/147845) fix(mcp): keep each capped log row with its full resource attributes
  - [#145361](https://github.com/PostHog/posthog/pull/145361) feat(mcp): let one query tool run several query kinds
  - [#148051](https://github.com/PostHog/posthog/pull/148051) fix(marketing-analytics): give each overcounted campaign its own steps
  - [#146968](https://github.com/PostHog/posthog/pull/146968) feat(mcp): show the cohorts-create messaging hint once per user
  - [#148006](https://github.com/PostHog/posthog/pull/148006) fix(mcp): pass the api error message field to the agent

## 1.1.0 — 2026-12-03

### Minor changes

- [645556d0190](https://github.com/PostHog/posthog/commit/645556d0190c36f8d700f1c58a9d46c25e07266f) Add `hog error-tracking bundle`, which bundles the Java and Kotlin source files of a build so error tracking shows source code on JVM stack frames. `upload` sends the bundle, and `process` bundles and uploads folders of the new `jvm` kind in one step. With `--meta-out`, `upload` and `process` write the bundle ID and the release ID into `posthog-meta.properties` for the PostHog server SDK. — Thanks @ablaszkiewicz!
- [4a9cd6301dc](https://github.com/PostHog/posthog/commit/4a9cd6301dccab52e3ecbff22eb6e2a1a2538b10) `hog setup` looks in your app for tools whose data PostHog can import into the data warehouse, such as Stripe, Supabase or a Postgres database, and ends with a link to connect each one. It reads package names, `.env` key names and script tags, never `.env` values. With telemetry on, it also records what it found in your project, as the Wizard does. — Thanks @rafaeelaudibert!

### Patch changes

- [5c686b75110](https://github.com/PostHog/posthog/commit/5c686b7511008133e6976d47de77d9de11bb0a87) When a proxy or firewall blocks PostHog, `hog auth login` and `hog setup` now fail with `host_unreachable` and say which host to allow through it, instead of a hint about self-hosted PostHog. — Thanks @MattBro!
- [a4219ca075f](https://github.com/PostHog/posthog/commit/a4219ca075f9bddb70dcf5f99012ee6ddb3e0947) A failed symbol upload now says which step failed. `upload_failed` is split into `upload_start_failed` when PostHog doesn't start the upload, `storage_upload_failed` when object storage refuses the file, and `storage_unreachable` when object storage doesn't answer. The JSON error carries the HTTP status as `http_status` when there is one. — Thanks @rafaeelaudibert!
- [91acf767f69](https://github.com/PostHog/posthog/commit/91acf767f6932e083f092452059a297bd02f8677) `hog setup` points every product at its `instrument-<product>` skill, such as `instrument-session-replay` and `instrument-mcp-analytics`. A product whose skill isn't published under that name yet gets a `hog skills search` command. — Thanks @rafaeelaudibert!
- Changes built into hog since v1.0.2, from these pull requests:

  - [#144813](https://github.com/PostHog/posthog/pull/144813) feat(alerts): add a per-alert setting to skip resolve notifications
  - [#136858](https://github.com/PostHog/posthog/pull/136858) feat(workflows): add resend sending domains to posthog during import
  - [#128025](https://github.com/PostHog/posthog/pull/128025) feat(mcp): let agents link and unlink a Slack thread after confirmation
  - [#142864](https://github.com/PostHog/posthog/pull/142864) feat(self-driving): list inbox reports on error tracking issue reads
  - [#146456](https://github.com/PostHog/posthog/pull/146456) chore(replay): move replay temporal code into products/session_replay
  - [#146579](https://github.com/PostHog/posthog/pull/146579) feat(signals): add mcp tools for project self-driving settings
  - [#140335](https://github.com/PostHog/posthog/pull/140335) fix(cohorts): write real-time cohorts with a hyphen
  - [#145365](https://github.com/PostHog/posthog/pull/145365) feat(mcp): link time series charts to posthog
  - [#144549](https://github.com/PostHog/posthog/pull/144549) feat(error-tracking): flag frames missing symbols in mcp issue tool
  - [#146592](https://github.com/PostHog/posthog/pull/146592) feat(signals): add per-scout rolling spend limits
  - [#147180](https://github.com/PostHog/posthog/pull/147180) feat(replay-vision): rename watch filters and reason field to highlight
  - [#147163](https://github.com/PostHog/posthog/pull/147163) chore(deps): Update @posthog/mcp to 1.11.0
  - [#143706](https://github.com/PostHog/posthog/pull/143706) feat(flags): delete a flag in several projects from the projects tab
  - [#147127](https://github.com/PostHog/posthog/pull/147127) feat(conversations): add ai handoffs tab behind a feature flag
  - [#145731](https://github.com/PostHog/posthog/pull/145731) feat(analytics): rename collections from the title and the collections list
  - [#142716](https://github.com/PostHog/posthog/pull/142716) feat(workflows): add the messaging scope for sending push notifications
  - [#146649](https://github.com/PostHog/posthog/pull/146649) feat(mcp): resolve skill aliases in learn, hog skills and the skills build
  - [#147033](https://github.com/PostHog/posthog/pull/147033) chore(deps): Update posthog-node to 6.4.1
  - [#147347](https://github.com/PostHog/posthog/pull/147347) chore(growth): split the health issues guide out of its scout skill
  - [#143650](https://github.com/PostHog/posthog/pull/143650) feat(error-tracking): resolve issues after an observed quiet period
  - [#141472](https://github.com/PostHog/posthog/pull/141472) feat(mcp): serve skills through the MCP skills extension
  - [#145916](https://github.com/PostHog/posthog/pull/145916) feat(mcp): stop serving scout skills through learn
  - [#146673](https://github.com/PostHog/posthog/pull/146673) feat(data-warehouse): list found sources on the connect page

- [a8e4398c3ad](https://github.com/PostHog/posthog/commit/a8e4398c3ad1a25eced2d4f56e363241b83d7c77) A release lookup or creation that PostHog refuses with 401 or 403 now fails as `access_denied`. On a 403, the hint says where to add the `error_tracking:write` scope for the credentials in use: the trusted workload policy for a CI job, `hog auth add` for a login, or the personal API key's settings. Any other command that PostHog refuses with 403 for a personal API key now names the same settings page. Other release failures keep their codes, and the JSON error carries the HTTP status as `http_status`. — Thanks @rafaeelaudibert!
- [ce35b56f294](https://github.com/PostHog/posthog/commit/ce35b56f294f9fec3728a311b5546df9b54bec2e) When `hog setup` can't check for events, it now says so and why, with `context.events.status` set to `failed`, instead of reporting that PostHog received no events. — Thanks @MattBro!
- [56bcd4022f1](https://github.com/PostHog/posthog/commit/56bcd4022f1fbc7db98908fd318fdfe7c93e5487) While a login waits for approval, `hog setup` now tells agents how long each run waits (`waitSeconds`, `maxRunSeconds`) and how many runs to make (`maxRuns`), and a run no longer waits longer than that when PostHog asks for slower polling. — Thanks @MattBro!
- [9a84b9eecab](https://github.com/PostHog/posthog/commit/9a84b9eecabe45a8ddcf7fbd51d19d8d2fb854f8) `hog setup --products` now adds products to a folder where PostHog is already set up, even when someone else set it up. hog logs in to the project in `posthog.json` if it needs to, updates the PostHog section in AGENTS.md, and gives your agent the product skills, without installing PostHog again. Once your agent has set the products up, the next `hog setup` turns them on. When the app already sends to a different project than the one you logged in to, `hog setup` tells your agent to keep the app's token and ask you which project to use. — Thanks @rafaeelaudibert!
- [270a9d8a431](https://github.com/PostHog/posthog/commit/270a9d8a4318f7c9c128de2ede0e9cf87b05a62d) `hog api` and `hog skills` now show a tool or skill behind a PostHog feature flag to a logged-in PostHog Cloud user whose flag is on, the way the PostHog MCP server does. Before, hog hid them from everyone. — Thanks @rafaeelaudibert!

## 1.0.2 — 2026-12-02

### Patch changes

- [d2fdfa5ba7c](https://github.com/PostHog/posthog/commit/d2fdfa5ba7c634f76f340938658f0115303d54c3) `hog api info`, `hog api schema` and `hog api call` now accept a tool name with the `posthog:` prefix that PostHog skills use, such as `posthog:project-get`. — Thanks @rafaeelaudibert!
- Changes built into hog since v1.0.1, from these pull requests:

  - [#145621](https://github.com/PostHog/posthog/pull/145621) chore(deps): Update posthog-node to 6.2.3
  - [#145881](https://github.com/PostHog/posthog/pull/145881) fix(mcp): leave flag-gated skills out of hog
  - [#146100](https://github.com/PostHog/posthog/pull/146100) feat(mcp): record refused learn skill names on the tool call event
  - [#146105](https://github.com/PostHog/posthog/pull/146105) fix(mcp): run experiment-list when experiment-get-all is called
  - [#146057](https://github.com/PostHog/posthog/pull/146057) chore(marketing-analytics): drop the setup plan mcp tool flag
  - [#145346](https://github.com/PostHog/posthog/pull/145346) feat(mcp): move the analytics query tools to product analytics
  - [#143434](https://github.com/PostHog/posthog/pull/143434) feat(conversations): add tags_mode to the ticket update endpoint
  - [#145871](https://github.com/PostHog/posthog/pull/145871) fix(workflows): say when Email Impact can count a sensitive email's sessions
  - [#131892](https://github.com/PostHog/posthog/pull/131892) feat(canvas): stop granting declared network origins to canvases
  - [#146199](https://github.com/PostHog/posthog/pull/146199) feat(mcp): let a guidance rule run as an arm of a placement experiment
  - [#144351](https://github.com/PostHog/posthog/pull/144351) perf(mcp): cut repeated work from the session handshake
  - [#145934](https://github.com/PostHog/posthog/pull/145934) fix(notebooks): update the title when a tool edit changes the heading
  - [#145675](https://github.com/PostHog/posthog/pull/145675) feat(signals): add goal presets to slack channel scout creation
  - [#142653](https://github.com/PostHog/posthog/pull/142653) fix(mcp): keep query timeouts and bad tool input out of error tracking
  - [#146202](https://github.com/PostHog/posthog/pull/146202) chore(business-knowledge): remove the product-business-knowledge flag
  - [#144551](https://github.com/PostHog/posthog/pull/144551) feat(service-accounts): add detail page and api key management
  - [#146253](https://github.com/PostHog/posthog/pull/146253) chore(deps): Update posthog-node to 6.3.0
  - [#144515](https://github.com/PostHog/posthog/pull/144515) fix(mcp): keep the sessionless default project across token refreshes
  - [#145579](https://github.com/PostHog/posthog/pull/145579) feat(today): make every rail item a custom place
  - [#144811](https://github.com/PostHog/posthog/pull/144811) feat(data-catalog): search metrics by key terms in product prompts
  - [#144810](https://github.com/PostHog/posthog/pull/144810) feat(data-catalog): tell agents to search metrics by key terms
  - [#145733](https://github.com/PostHog/posthog/pull/145733) feat(signals): close inbox reports after 14 days without activity
  - [#145932](https://github.com/PostHog/posthog/pull/145932) fix(engineering-analytics): reject bad dates and unknown keys
  - [#145840](https://github.com/PostHog/posthog/pull/145840) fix(messaging): say email idempotency keys last 7 days, not 24 hours
  - [#145790](https://github.com/PostHog/posthog/pull/145790) chore(metrics): say which PromQL form the quantile builder matches
  - [#146191](https://github.com/PostHog/posthog/pull/146191) fix(signals): run canonical operational scouts at no charge
  - [#142121](https://github.com/PostHog/posthog/pull/142121) feat(self-driving): point agents at the inbox list, with evals
  - [#145844](https://github.com/PostHog/posthog/pull/145844) chore(web-analytics): split the web traffic guide out of its scout skill
  - [#145900](https://github.com/PostHog/posthog/pull/145900) chore(cdp): split the data pipelines guide out of its scout skill
  - [#145902](https://github.com/PostHog/posthog/pull/145902) chore(surveys): split the survey responses guide out of its scout skill
  - [#145906](https://github.com/PostHog/posthog/pull/145906) chore(conversations): split the support inbox guide out of its scout skill
  - [#145973](https://github.com/PostHog/posthog/pull/145973) chore(product-analytics): split the tracking coverage guide out of its scout skill
  - [#140741](https://github.com/PostHog/posthog/pull/140741) fix(data-warehouse): derive source status from enabled tables everywhere
  - [#146503](https://github.com/PostHog/posthog/pull/146503) chore(renovate): give each weekly group its own window
  - [#145962](https://github.com/PostHog/posthog/pull/145962) chore(web-analytics): split the csp violations guide out of its scout skill
  - [#146398](https://github.com/PostHog/posthog/pull/146398) fix(aeo): gate AI visibility skills on the access flag
  - [#146365](https://github.com/PostHog/posthog/pull/146365) revert(messaging): remove message category support from code-sent emails
  - [#124538](https://github.com/PostHog/posthog/pull/124538) fix(experiments): stop telling users about the setup context tool
  - [#136057](https://github.com/PostHog/posthog/pull/136057) fix(dashboards): accept a json array for the tags list filter
  - [#146642](https://github.com/PostHog/posthog/pull/146642) feat(dashboards): add a v2 dashboards list page with undoable delete

- [1cc14fef256](https://github.com/PostHog/posthog/commit/1cc14fef256e80d2c346709e2626795f0244ac43) `hog setup --reviewed` counts only once setup has asked for the review, so an agent that passes it right after installing PostHog now reads the install rules again before setup finishes. — Thanks @rafaeelaudibert!
- [331e5220aa5](https://github.com/PostHog/posthog/commit/331e5220aa518d9c69deb116839b60069764d30e) The install scripts now open by saying that they add PostHog to your project, and that the next step is to run `hog setup` in the project's folder. — Thanks @rafaeelaudibert!

## 1.0.1 — 2026-12-01

### Patch changes

- [6dbb75ecefa](https://github.com/PostHog/posthog/commit/6dbb75ecefa3f265ddbf55e41928b0f9b05285f1) When the uploaded files aren't in a git repository, like Xcode's DerivedData, hog reads the commit and branch from the repository it runs in. — Thanks @rafaeelaudibert!
- [1061a975995](https://github.com/PostHog/posthog/commit/1061a975995d45b875e230b317f3796dbea09da7) fix(replay-vision): read the variants gate and the scope rules off the scope — Thanks @ksvat!
- [6dbb75ecefa](https://github.com/PostHog/posthog/commit/6dbb75ecefa3f265ddbf55e41928b0f9b05285f1) A dry run of `hog error-tracking upload` for Hermes maps no longer fails after a dry run of `hog error-tracking clone`, which writes no chunk ID. — Thanks @rafaeelaudibert!
- Changes built into hog since v1.0.0, from these pull requests:

  - [#143475](https://github.com/PostHog/posthog/pull/143475) fix(skills): page skill-file-get content for long bundled files
  - [#145194](https://github.com/PostHog/posthog/pull/145194) fix(business-knowledge): stop two mcp tools failing for agents
  - [#144618](https://github.com/PostHog/posthog/pull/144618) fix(mcp): scan quoted strings in log redaction in linear time
  - [#144640](https://github.com/PostHog/posthog/pull/144640) chore(deps): Update @posthog/mcp to 1.10.0
  - [#145292](https://github.com/PostHog/posthog/pull/145292) fix(signals): link scout config update and retrieve to the scout page
  - [#145009](https://github.com/PostHog/posthog/pull/145009) chore(deps): Update posthog-js-lite to 4.14.2
  - [#145221](https://github.com/PostHog/posthog/pull/145221) fix(billing): validate usage_types values in proxy and MCP schema
  - [#144658](https://github.com/PostHog/posthog/pull/144658) fix(deps): upgrade vite to patched releases
  - [#140298](https://github.com/PostHog/posthog/pull/140298) feat(error-tracking): let an issue be resolved until a new release
  - [#145495](https://github.com/PostHog/posthog/pull/145495) feat(workflows): reuse the cached audience count for MCP previews
  - [#143677](https://github.com/PostHog/posthog/pull/143677) feat(error-tracking): expose releases as mcp tools
  - [#145437](https://github.com/PostHog/posthog/pull/145437) feat(billing): add mcp analytics events to the usage tab
  - [#145085](https://github.com/PostHog/posthog/pull/145085) feat(customer-analytics): let scouts write feature requests
  - [#144854](https://github.com/PostHog/posthog/pull/144854) feat(workflows): send custom headers on a code send
  - [#144831](https://github.com/PostHog/posthog/pull/144831) fix(cohorts): correct what mcp tools say about realtime cohorts
  - [#145720](https://github.com/PostHog/posthog/pull/145720) fix(dev): scope service file watchers
  - [#144274](https://github.com/PostHog/posthog/pull/144274) feat(aio): count decision model evals in the usage report
  - [#145683](https://github.com/PostHog/posthog/pull/145683) feat(signals): build a slack channel scout with an agent
  - [#144855](https://github.com/PostHog/posthog/pull/144855) feat(workflows): tag a code send
  - [#141582](https://github.com/PostHog/posthog/pull/141582) feat(mcp): serve context-mill skills by their own header
  - [#141764](https://github.com/PostHog/posthog/pull/141764) feat(data-warehouse): add warehouse console pages to the data area

## 1.0.0 — 2026-11-30

### Major changes

- [84b15f51775](https://github.com/PostHog/posthog/commit/84b15f51775cd8f249f450f9e1e251ed45d1f8d7) hog is now 1.0.0, the stable PostHog command line and the successor to posthog-cli. From here on, breaking changes only ship in a new major version, so `hog@^1` is safe to depend on. Moving from posthog-cli? Follow the [migration guide](https://posthog.com/docs/cli/migrating). — Thanks @rafaeelaudibert!

### Minor changes

- [cc19f5070ab](https://github.com/PostHog/posthog/commit/cc19f5070aba0e5ecf39ce37d50cd1083a414ef2) `hog upgrade --channel beta` follows prerelease versions of hog, and `--channel stable` goes back. hog remembers the channel for later upgrades and update checks. A prerelease never reaches the stable channel, npm's `latest` tag or Homebrew. — Thanks @rafaeelaudibert!
- [3e8bbe88008](https://github.com/PostHog/posthog/commit/3e8bbe88008aeed6e49a5bb9c03ab195a7a8a910) At a terminal with color, hog now shows PostHog's colors: `hog --version` starts with the logo's four colors, spinners rotate them or draw a tiny bar chart, and `hog` alone and a finished `hog setup` draw the PostHog logomark, in cream on dark terminals. Agents, pipes and `NO_COLOR` see no change. — Thanks @rafaeelaudibert!
- [153d1bcdef5](https://github.com/PostHog/posthog/commit/153d1bcdef5737801e6d1468e00c68e0be478e2c) Add `hog completion <shell>`, which prints a Tab completion script for bash, zsh or fish. It completes commands, options and their values, and Homebrew installs it for you. — Thanks @rafaeelaudibert!

### Patch changes

- Changes built into hog since v0.3.0, from these pull requests:

  - [#142556](https://github.com/PostHog/posthog/pull/142556) feat(web-analytics): set up ai visibility in a three-step wizard
  - [#142956](https://github.com/PostHog/posthog/pull/142956) feat(workflows): record the entry attempt and capture each workflow's first real send
  - [#142728](https://github.com/PostHog/posthog/pull/142728) feat(signals): queue scout messages through owner-set routes
  - [#143239](https://github.com/PostHog/posthog/pull/143239) feat(mcp): add the messaging placement registry and report guidance flag exposure
  - [#139025](https://github.com/PostHog/posthog/pull/139025) chore(deps): Update posthog-node to 6.2.0
  - [#143350](https://github.com/PostHog/posthog/pull/143350) feat(business-knowledge): choose which libraries learned sources join
  - [#143108](https://github.com/PostHog/posthog/pull/143108) feat(experiments): pause metric recalculations with an instance setting
  - [#143429](https://github.com/PostHog/posthog/pull/143429) feat(signals): set a high bar and shorter limits for scout messages
  - [#142960](https://github.com/PostHog/posthog/pull/142960) feat(visual-review): let review decisions carry across pushes of a pr
  - [#143099](https://github.com/PostHog/posthog/pull/143099) feat(stamphog): add stamp --allow-broadcast to ask a channel for review
  - [#143490](https://github.com/PostHog/posthog/pull/143490) feat(aeo): manage prompt topics
  - [#143525](https://github.com/PostHog/posthog/pull/143525) feat(signals): let scout owners set the message cap per scout
  - [#143987](https://github.com/PostHog/posthog/pull/143987) fix(autoresearch): compare candidates with the champion refit on the same run
  - [#143924](https://github.com/PostHog/posthog/pull/143924) feat(signals): page through a scout's full run, report and signal history
  - [#144136](https://github.com/PostHog/posthog/pull/144136) feat(signals): list scout messages through the api and mcp
  - [#144008](https://github.com/PostHog/posthog/pull/144008) feat(mcp): derive $session_id from the conversation id clients send in_meta
  - [#144299](https://github.com/PostHog/posthog/pull/144299) chore(deps): Update posthog-node to 6.2.1
  - [#143122](https://github.com/PostHog/posthog/pull/143122) fix(mcp): retry read-only posts on transport failure
  - [#136655](https://github.com/PostHog/posthog/pull/136655) chore(deps): Update @posthog/mcp to 1.9.0
  - [#143321](https://github.com/PostHog/posthog/pull/143321) feat(experiments): give each health check the end of the data it read
  - [#144458](https://github.com/PostHog/posthog/pull/144458) fix(mcp): support warehouse-native experiments in health mcp calls
  - [#144378](https://github.com/PostHog/posthog/pull/144378) chore(async-migrations): remove the async migrations framework
  - [#144452](https://github.com/PostHog/posthog/pull/144452) fix(experiments): hold the result-ready note on young or biased results
  - [#137770](https://github.com/PostHog/posthog/pull/137770) feat(mcp): suggest self-driving activation during error triage
  - [#140067](https://github.com/PostHog/posthog/pull/140067) feat(mcp): limit learn to served skills behind a flag
  - [#141469](https://github.com/PostHog/posthog/pull/141469) feat(product-tours): remove product tours from the app and toolbar
  - [#144732](https://github.com/PostHog/posthog/pull/144732) fix(cdp): stop failing agent test invocations and enabled creates
  - [#144812](https://github.com/PostHog/posthog/pull/144812) feat(wizard): add mcp endpoints for wizard
  - [#144591](https://github.com/PostHog/posthog/pull/144591) fix(experiments): reject null for deleted in the experiment API
  - [#144737](https://github.com/PostHog/posthog/pull/144737) fix(mcp): accept the client \_meta conversation id as a context handle
  - [#142821](https://github.com/PostHog/posthog/pull/142821) feat(experiments): pick a flag with rules when creating an experiment

- [d65dd7954a5](https://github.com/PostHog/posthog/commit/d65dd7954a52484b910ad82864cda96be235c69f) Web analytics comparisons in `query-web-overview` and `query-web-stats` now cover complete days on both sides, and `query-web-vitals` lists each band worst page first with a sample count, cleaned paths and a `minSamples` floor. — Thanks @lricoy!
- [200bd4c2719](https://github.com/PostHog/posthog/commit/200bd4c27193223791a77d4035d269fa7db0a9a4) `hog schema pull --language golang` generates posthog-go 2.x code when the nearest `go.mod` requires it. `"sdk"` in `posthog.json` or `--sdk` overrides that. — Thanks @eli-r-ph!
- [f3654cdf16c](https://github.com/PostHog/posthog/commit/f3654cdf16c4bbb7cfbdc270e0d65673f1c429e4) Usage telemetry now records which tool `hog api call` ran, and `hog api call` sends the `$mcp_tool_call` event posthog-cli sends. Both go out after the command ends, and the usual opt-outs turn them off. — Thanks @rafaeelaudibert!
- [9967db1a8ac](https://github.com/PostHog/posthog/commit/9967db1a8ac33db9384895e214e0e6e5b81ad624) `hog api call integrations-list` knows the AWS role integration for data warehouse sources. — Thanks @danielcarletti!
- [bb89418e045](https://github.com/PostHog/posthog/commit/bb89418e045f0762a8de8395e297a686118f51c8) `hog api call batch-export-create` and `batch-export-update` can move an export to the new events schema. — Thanks @rossgray!
- [40c20db3602](https://github.com/PostHog/posthog/commit/40c20db36024b25792183786fbf94e3530e8add4) hog's workload token errors now link to the OIDC docs at their new address, https://posthog.com/docs/api/oidc. — Thanks @rafaeelaudibert!

## 0.3.0 — 2026-11-26

### Minor changes

- [0a796e79dbe](https://github.com/PostHog/posthog/commit/0a796e79dbea0110378dd4d9aa9a3d059fd8ba8e) `hog setup` now runs the setup steps, and `hog setup status` shows where the setup stands. `hog setup next` is gone: run `hog setup` instead. — Thanks @rafaeelaudibert!
- [108218d0f6d](https://github.com/PostHog/posthog/commit/108218d0f6db43b16ca0282e7ce2061485f148cc) `hog setup` now gives coding agents the exact login and wrap-up messages to send you, so you always get the link, the sign-up and region notes, and what to try next. When you pick session replay or error tracking, setup turns on session recording or exception capture in your project, and the install step names the skill for each other product you picked. A login you reject in the browser now ends the setup with a clear message, instead of an agent installing PostHog without a token. — Thanks @rafaeelaudibert!

### Patch changes

- [49ea501bd1d](https://github.com/PostHog/posthog/commit/49ea501bd1daf65305a8d3012aeeb1dc0a7e7647) In CI, hog now accepts a workload token from PostHog only when its `token_type` is `Bearer`, and it stops with an error when PostHog answers the exchange with a redirect, instead of sending the job's OIDC token to the new address. Logging in, renewing a login and `hog auth logout` also stop on a redirect instead of sending the device code or refresh token to the new address. — Thanks @rafaeelaudibert!
- Changes built into hog since v0.2.1, from these pull requests:

  - [#141655](https://github.com/PostHog/posthog/pull/141655) feat(marketing-analytics): warn when search spend has no search term
  - [#142573](https://github.com/PostHog/posthog/pull/142573) feat(workflows): page message templates and filter them by creator
  - [#141817](https://github.com/PostHog/posthog/pull/141817) feat(messaging): add template click_tracking_enabled setting and sync to workflows
  - [#142527](https://github.com/PostHog/posthog/pull/142527) feat(agent-transcripts): ask ai signups for their agent transcript
  - [#142154](https://github.com/PostHog/posthog/pull/142154) feat(tags): add tag management UI and navigation

- [8d444828722](https://github.com/PostHog/posthog/commit/8d444828722032f6cc81ef91f6a2a122b3b84bf8) `hog setup` no longer has the agent ask what PostHog is for. The agent works it out from the conversation and the code, and goes straight on to the login. — Thanks @rafaeelaudibert!

## 0.2.1 — 2026-11-26

### Patch changes

- [80884f7c8eb](https://github.com/PostHog/posthog/commit/80884f7c8eb418ca08e98e462983bbfac434b024) Tool results from the PostHog MCP are no longer shortened to 100,000 tokens. Only clients with their own documented limit, such as Codex, get a shortened result. — Thanks @richardsolomou!
- [b99a19bc9cc](https://github.com/PostHog/posthog/commit/b99a19bc9cca775a5a55ed858fc06da1250b8dc9) fix(mcp): run the path cleaning sample preview in ClickHouse — Thanks @richardsolomou!
- Changes built into hog since v0.2.0, from these pull requests:

  - [#141604](https://github.com/PostHog/posthog/pull/141604) feat(aeo): cap active ai visibility prompts per team
  - [#142406](https://github.com/PostHog/posthog/pull/142406) feat(cohorts): add mcp tool to turn realtime on and off
  - [#141651](https://github.com/PostHog/posthog/pull/141651) feat(marketing-analytics): show server data gaps in recommendations
  - [#141002](https://github.com/PostHog/posthog/pull/141002) feat(experiments): run the after-launch health checks on a draft at launch
  - [#142110](https://github.com/PostHog/posthog/pull/142110) feat(signals): compact inbox list rows and defaults for mcp
  - [#142422](https://github.com/PostHog/posthog/pull/142422) fix(mcp): keep the knowledge availability answer for an hour
  - [#138743](https://github.com/PostHog/posthog/pull/138743) fix(feature-flags): let mcp flag tools set and keep release condition names
  - [#142317](https://github.com/PostHog/posthog/pull/142317) chore(aio): remove the llma-tagger-list mcp redirect

## 0.2.0 — 2026-11-25

### Minor changes

- [4f4d0f70c79](https://github.com/PostHog/posthog/commit/4f4d0f70c7921500da7004d83c5dab29cdad44be) hog now shows notices from PostHog after a command, such as a version reaching its end of support, with the update command for your install. They come in the release manifest and in PostHog API answers, so CI jobs with update checks off get them too. People see one line on stderr, agents get a JSON line, and GitHub Actions jobs also get an annotation on the run summary. — Thanks @rafaeelaudibert!

### Patch changes

- [4f4d0f70c79](https://github.com/PostHog/posthog/commit/4f4d0f70c7921500da7004d83c5dab29cdad44be) fix(mcp): run a bare sql string sent to execute-sql as its query — Thanks @rafaeelaudibert!
- [4f4d0f70c79](https://github.com/PostHog/posthog/commit/4f4d0f70c7921500da7004d83c5dab29cdad44be) fix(mcp): keep the next-page hint on exec text results — Thanks @rafaeelaudibert!
- [4f4d0f70c79](https://github.com/PostHog/posthog/commit/4f4d0f70c7921500da7004d83c5dab29cdad44be) feat(dashboards): add dashboards v2 scene — Thanks @rafaeelaudibert!
- [4f4d0f70c79](https://github.com/PostHog/posthog/commit/4f4d0f70c7921500da7004d83c5dab29cdad44be) feat(mcp): split writes from exec so clients can always allow reads — Thanks @rafaeelaudibert!
- [4f4d0f70c79](https://github.com/PostHog/posthog/commit/4f4d0f70c7921500da7004d83c5dab29cdad44be) hog keeps the indentation and the trailing newline of posthog.json when it updates the file, as `hog auth login` and `hog schema pull` do. — Thanks @rafaeelaudibert!
- [4f4d0f70c79](https://github.com/PostHog/posthog/commit/4f4d0f70c7921500da7004d83c5dab29cdad44be) fix(cli): tell agents when the user can approve a hog ci setup request — Thanks @rafaeelaudibert!
- [4f4d0f70c79](https://github.com/PostHog/posthog/commit/4f4d0f70c7921500da7004d83c5dab29cdad44be) fix(mcp): keep expected errors out of error tracking — Thanks @rafaeelaudibert!
- [4f4d0f70c79](https://github.com/PostHog/posthog/commit/4f4d0f70c7921500da7004d83c5dab29cdad44be) feat(stamphog): skip owner review requests on fully attested pull requests — Thanks @rafaeelaudibert!
- [4f4d0f70c79](https://github.com/PostHog/posthog/commit/4f4d0f70c7921500da7004d83c5dab29cdad44be) fix(mcp): remove deprecated recording_domains from project-settings-update — Thanks @rafaeelaudibert!
- [4f4d0f70c79](https://github.com/PostHog/posthog/commit/4f4d0f70c7921500da7004d83c5dab29cdad44be) `hog error-tracking clone` and Hermes uploads now read, write and package sourcemaps in hog-worker, with the same Rust code posthog-cli runs. — Thanks @rafaeelaudibert!
- [4f4d0f70c79](https://github.com/PostHog/posthog/commit/4f4d0f70c7921500da7004d83c5dab29cdad44be) feat(workflows): warn api callers when a workflow is live on the test sender — Thanks @rafaeelaudibert!
- [09c358de247](https://github.com/PostHog/posthog/commit/09c358de2473e1881dc5d9ac7cb2b97c2ae8d4e8) feat(groups): expose group management to MCP — Thanks @thmsobrmlr!
- [4f4d0f70c79](https://github.com/PostHog/posthog/commit/4f4d0f70c7921500da7004d83c5dab29cdad44be) feat(cli): make hog auth status easy for a person to scan — Thanks @rafaeelaudibert!
- [4f4d0f70c79](https://github.com/PostHog/posthog/commit/4f4d0f70c7921500da7004d83c5dab29cdad44be) feat(mcp): add organization-create tool — Thanks @rafaeelaudibert!
- [4f4d0f70c79](https://github.com/PostHog/posthog/commit/4f4d0f70c7921500da7004d83c5dab29cdad44be) feat(marketing-analytics): detect applied keyword gaps and brand negatives — Thanks @rafaeelaudibert!
- [4f4d0f70c79](https://github.com/PostHog/posthog/commit/4f4d0f70c7921500da7004d83c5dab29cdad44be) feat(workflows): let an email tool import ask for settings before it starts — Thanks @rafaeelaudibert!
- [4f4d0f70c79](https://github.com/PostHog/posthog/commit/4f4d0f70c7921500da7004d83c5dab29cdad44be) feat(cli): show people a short hog overview and add hog whoami — Thanks @rafaeelaudibert!
- [4f4d0f70c79](https://github.com/PostHog/posthog/commit/4f4d0f70c7921500da7004d83c5dab29cdad44be) chore(deps): upgrade to kea-typegen 3.9 and typescript 7.1 beta — Thanks @rafaeelaudibert!
- [4f4d0f70c79](https://github.com/PostHog/posthog/commit/4f4d0f70c7921500da7004d83c5dab29cdad44be) feat(workflows): push message templates can be made transactional — Thanks @rafaeelaudibert!
- [4f4d0f70c79](https://github.com/PostHog/posthog/commit/4f4d0f70c7921500da7004d83c5dab29cdad44be) chore(cli): count generated schema changes only where hog runs them — Thanks @rafaeelaudibert!
- [4f4d0f70c79](https://github.com/PostHog/posthog/commit/4f4d0f70c7921500da7004d83c5dab29cdad44be) feat(metrics): find metric attributes by their values — Thanks @rafaeelaudibert!
- [4f4d0f70c79](https://github.com/PostHog/posthog/commit/4f4d0f70c7921500da7004d83c5dab29cdad44be) fix(signals): let a person's agents work under their report claim — Thanks @rafaeelaudibert!
- [4f4d0f70c79](https://github.com/PostHog/posthog/commit/4f4d0f70c7921500da7004d83c5dab29cdad44be) feat(customer-analytics): tag customer tasks — Thanks @rafaeelaudibert!
- [4f4d0f70c79](https://github.com/PostHog/posthog/commit/4f4d0f70c7921500da7004d83c5dab29cdad44be) feat(signals): list recently ended monitoring reports with their outcome — Thanks @rafaeelaudibert!
- [4f4d0f70c79](https://github.com/PostHog/posthog/commit/4f4d0f70c7921500da7004d83c5dab29cdad44be) fix(signals): expire spend receipts after three months — Thanks @rafaeelaudibert!
- [4f4d0f70c79](https://github.com/PostHog/posthog/commit/4f4d0f70c7921500da7004d83c5dab29cdad44be) fix(signals): tell agents which inbox reports are free to take — Thanks @rafaeelaudibert!
- [4f4d0f70c79](https://github.com/PostHog/posthog/commit/4f4d0f70c7921500da7004d83c5dab29cdad44be) chore(aio): remove the `llma-tagger-test-hog` tool — Thanks @rafaeelaudibert!
- [4f4d0f70c79](https://github.com/PostHog/posthog/commit/4f4d0f70c7921500da7004d83c5dab29cdad44be) Every install of hog now includes hog-worker, the program that reads and writes build output for `hog error-tracking`, and `hog upgrade` and the install scripts replace the two together. On Alpine and other musl systems, the install script now names the missing `libstdc++` and `libgcc` packages when hog can't start without them. — Thanks @rafaeelaudibert!
- [4f4d0f70c79](https://github.com/PostHog/posthog/commit/4f4d0f70c7921500da7004d83c5dab29cdad44be) chore(data-catalog): point agents at metric-list for catalog checks — Thanks @rafaeelaudibert!
- [4f4d0f70c79](https://github.com/PostHog/posthog/commit/4f4d0f70c7921500da7004d83c5dab29cdad44be) fix(signals): write task commits only to the reports they target — Thanks @rafaeelaudibert!
- [4f4d0f70c79](https://github.com/PostHog/posthog/commit/4f4d0f70c7921500da7004d83c5dab29cdad44be) chore(deps): update posthog-node to 6.0.4 in nodejs and services/mcp — Thanks @rafaeelaudibert!
- [ed6c73fdb0c](https://github.com/PostHog/posthog/commit/ed6c73fdb0c5827f7c87c7521c33810e356cbd62) feat(signals): monitor pull request impact — Thanks @oliverb123!
- [4f4d0f70c79](https://github.com/PostHog/posthog/commit/4f4d0f70c7921500da7004d83c5dab29cdad44be) feat(replay-vision): teach the agent tools a scanner scope — Thanks @rafaeelaudibert!
- [26721059792](https://github.com/PostHog/posthog/commit/26721059792616ed0014e1d2eeb18b2c864acacb) perf(mcp): cut the context agents spend on tool output and schemas — Thanks @richardsolomou!
- [4f4d0f70c79](https://github.com/PostHog/posthog/commit/4f4d0f70c7921500da7004d83c5dab29cdad44be) feat(mcp): name more harnesses and drop structuredContent by default — Thanks @rafaeelaudibert!
- [4f4d0f70c79](https://github.com/PostHog/posthog/commit/4f4d0f70c7921500da7004d83c5dab29cdad44be) feat(marketing-analytics): mark recommendations applied when ads show the change — Thanks @rafaeelaudibert!
- [4f4d0f70c79](https://github.com/PostHog/posthog/commit/4f4d0f70c7921500da7004d83c5dab29cdad44be) feat(notebooks): add notebook app builder — Thanks @rafaeelaudibert!
- [4f4d0f70c79](https://github.com/PostHog/posthog/commit/4f4d0f70c7921500da7004d83c5dab29cdad44be) feat(business-knowledge): give libraries their own tab and page — Thanks @rafaeelaudibert!
- [4f4d0f70c79](https://github.com/PostHog/posthog/commit/4f4d0f70c7921500da7004d83c5dab29cdad44be) fix(mcp): run exec search patterns through a linear-time regex engine — Thanks @rafaeelaudibert!
- [4f4d0f70c79](https://github.com/PostHog/posthog/commit/4f4d0f70c7921500da7004d83c5dab29cdad44be) feat(workflows): publish preview says when it moves steps onto the test sender — Thanks @rafaeelaudibert!
- [4f4d0f70c79](https://github.com/PostHog/posthog/commit/4f4d0f70c7921500da7004d83c5dab29cdad44be) fix(cli): read only the xml entities in an info.plist — Thanks @rafaeelaudibert!
- [4f4d0f70c79](https://github.com/PostHog/posthog/commit/4f4d0f70c7921500da7004d83c5dab29cdad44be) feat(aio): support updates and deletes for offline evaluations — Thanks @rafaeelaudibert!
- [4f4d0f70c79](https://github.com/PostHog/posthog/commit/4f4d0f70c7921500da7004d83c5dab29cdad44be) `hog error-tracking upload` now reads ELF files, Mach-O files and dSYM bundles in hog-worker, with the same Rust code posthog-cli runs. — Thanks @rafaeelaudibert!
- [4f4d0f70c79](https://github.com/PostHog/posthog/commit/4f4d0f70c7921500da7004d83c5dab29cdad44be) feat(auth): remove legacy team secret token paths — Thanks @rafaeelaudibert!
- [4f4d0f70c79](https://github.com/PostHog/posthog/commit/4f4d0f70c7921500da7004d83c5dab29cdad44be) `hog error-tracking upload` and `process` now build JavaScript and ProGuard symbol sets in hog-worker, and `--delete-after` cleans up there too. The uploads and the files are the same, and a large build takes far less time and memory. — Thanks @rafaeelaudibert!
- [4f4d0f70c79](https://github.com/PostHog/posthog/commit/4f4d0f70c7921500da7004d83c5dab29cdad44be) feat(workflows): import suppressions and unsubscribe groups from sendgrid — Thanks @rafaeelaudibert!
- Changes built into hog since v0.1.0, from these pull requests:

  - [#138212](https://github.com/PostHog/posthog/pull/138212) fix(messaging): report only listed addresses as removed from suppressions
  - [#138661](https://github.com/PostHog/posthog/pull/138661) feat(releases): split area and release object flags
  - [#137271](https://github.com/PostHog/posthog/pull/137271) fix(warehouse-sources): record how setup was called in created_via
  - [#138705](https://github.com/PostHog/posthog/pull/138705) fix(signals): rank anomaly search's recent order by buckets ago
  - [#138293](https://github.com/PostHog/posthog/pull/138293) fix(mcp): keep an empty metric catalog answer for ten minutes
  - [#138072](https://github.com/PostHog/posthog/pull/138072) fix(mcp): unwrap stringified JSON objects in exec call input
  - [#136037](https://github.com/PostHog/posthog/pull/136037) feat(signals): let an opted-in scout start report actions
  - [#138905](https://github.com/PostHog/posthog/pull/138905) fix(data-modeling): leave models that don't compile out of a manual run
  - [#138967](https://github.com/PostHog/posthog/pull/138967) feat(signals): filter the inbox report list and mcp tool by tag
  - [#134901](https://github.com/PostHog/posthog/pull/134901) feat(signals): tell scouts who started a discussion on their report
  - [#138964](https://github.com/PostHog/posthog/pull/138964) feat(signals): add an if_updated_at precondition to scratchpad remember
  - [#138490](https://github.com/PostHog/posthog/pull/138490) feat(workflows): import resend contacts as people
  - [#139193](https://github.com/PostHog/posthog/pull/139193) feat(signals): let a scout be granted the resolve_conflicts report action
  - [#138975](https://github.com/PostHog/posthog/pull/138975) feat(signals): keep earlier versions of a scratchpad entry
  - [#138903](https://github.com/PostHog/posthog/pull/138903) fix(mcp): audit read-only hints on tools that need write scopes
  - [#139385](https://github.com/PostHog/posthog/pull/139385) feat(replay-vision): offer a scheduled scanner after on-demand scans
  - [#138968](https://github.com/PostHog/posthog/pull/138968) feat(signals): add a key_prefix filter to scout scratchpad search
  - [#139473](https://github.com/PostHog/posthog/pull/139473) fix(signals): sort anomaly search's recent order by flagged bucket end
  - [#139589](https://github.com/PostHog/posthog/pull/139589) chore(messaging): drop the beta flag from the supabase auth email mcp tools
  - [#139479](https://github.com/PostHog/posthog/pull/139479) perf(signals): remove the 30-day baseline window from anomaly search
  - [#139600](https://github.com/PostHog/posthog/pull/139600) feat(signals): tell scouts when a scratchpad key was expired or changed
  - [#139481](https://github.com/PostHog/posthog/pull/139481) fix(signals): report the anomaly search series cap
  - [#139519](https://github.com/PostHog/posthog/pull/139519) feat(endpoints): tag queries with execution id and enrich run logs
  - [#139550](https://github.com/PostHog/posthog/pull/139550) fix(endpoints): clean up never-called materializations, count oauth runs
  - [#139488](https://github.com/PostHog/posthog/pull/139488) feat(signals): hide noisy series from anomaly search by default
  - [#139667](https://github.com/PostHog/posthog/pull/139667) feat(signals): let agents add and remove inbox plan steps over mcp
  - [#139755](https://github.com/PostHog/posthog/pull/139755) feat(workflows): give new api email steps the editor's default sender
  - [#139696](https://github.com/PostHog/posthog/pull/139696) fix(signals): drop the rate order and return one checked-through time
  - [#139693](https://github.com/PostHog/posthog/pull/139693) fix(signals): apply a minimum range to weekly and monthly anomaly search
  - [#133544](https://github.com/PostHog/posthog/pull/133544) feat(visual-review): gate merges on the commit status in ledger mode
  - [#140181](https://github.com/PostHog/posthog/pull/140181) fix(mcp): check connection scopes before running a tool remotely
  - [#140236](https://github.com/PostHog/posthog/pull/140236) fix(mcp): give repair cdc the long-running api timeout
  - [#140036](https://github.com/PostHog/posthog/pull/140036) feat(signals): scope the anomalies tab to insights the person viewed
  - [#140007](https://github.com/PostHog/posthog/pull/140007) fix(workflows): say that sensitive emails keep click tracking
  - [#139952](https://github.com/PostHog/posthog/pull/139952) fix(workflows): leave step items out of the provider imports list
  - [#137917](https://github.com/PostHog/posthog/pull/137917) feat(data-warehouse): fill template variables in the s3 destination prefix
  - [#140296](https://github.com/PostHog/posthog/pull/140296) feat(stamphog): review a refused pr again when people answer it
  - [#140308](https://github.com/PostHog/posthog/pull/140308) chore(data-catalog): remove relationship proposal confidence
  - [#140113](https://github.com/PostHog/posthog/pull/140113) feat(workflows): import audiences, templates and campaigns from mailchimp
  - [#138007](https://github.com/PostHog/posthog/pull/138007) feat(data-warehouse): fill template variables in the azure blob destination prefix
  - [#140577](https://github.com/PostHog/posthog/pull/140577) feat(mcp): use the @posthog/brand logomark in MCP Apps
  - [#140435](https://github.com/PostHog/posthog/pull/140435) chore(aio): remove tagger pages, list API, and MCP tool
  - [#140479](https://github.com/PostHog/posthog/pull/140479) feat(error-tracking): check tag rules on every exception in a daily sweep
  - [#138455](https://github.com/PostHog/posthog/pull/138455) feat(aeo): add an engine by topic mention heatmap to the overview
  - [#128489](https://github.com/PostHog/posthog/pull/128489) feat(conversations): let mcp clients attach images to ticket replies
  - [#140379](https://github.com/PostHog/posthog/pull/140379) fix(autoresearch): own the training launch gate
  - [#140699](https://github.com/PostHog/posthog/pull/140699) fix(review-hog): default the review trigger to a standard review
  - [#140517](https://github.com/PostHog/posthog/pull/140517) feat(notebooks): save sql results as warehouse tables and cohorts
  - [#141075](https://github.com/PostHog/posthog/pull/141075) fix(mcp): keep saved chart and alert grouping settings on update
  - [#141052](https://github.com/PostHog/posthog/pull/141052) feat(mcp): keep unknown keys in stored schema_ref params
  - [#141145](https://github.com/PostHog/posthog/pull/141145) chore(cli): release hog v0.1.1
  - [#140983](https://github.com/PostHog/posthog/pull/140983) feat(experiments): return draft health findings in the mcp launch result
  - [#141081](https://github.com/PostHog/posthog/pull/141081) feat(notebooks): version published app sources and input defaults
  - [#140978](https://github.com/PostHog/posthog/pull/140978) feat(autoresearch): add a monthly project training budget
  - [#140489](https://github.com/PostHog/posthog/pull/140489) feat(signals): add slack channel scouts to the inbox sources tab
  - [#141061](https://github.com/PostHog/posthog/pull/141061) feat(error-tracking): add an on-demand summarize action for issues
  - [#140709](https://github.com/PostHog/posthog/pull/140709) chore(aio): remove the tagger api scope and access-control resource
  - [#140689](https://github.com/PostHog/posthog/pull/140689) fix(warehouse-sources): run a manual sync of a failing table
  - [#140731](https://github.com/PostHog/posthog/pull/140731) feat(aeo): onboard ai visibility teams through the early-access flag
  - [#127296](https://github.com/PostHog/posthog/pull/127296) feat(workflows): let agents set up an email sending domain via mcp
  - [#140710](https://github.com/PostHog/posthog/pull/140710) feat(data-warehouse): record when a sync last checked its source
  - [#141585](https://github.com/PostHog/posthog/pull/141585) chore(cli): release hog v0.2.0
  - [#141667](https://github.com/PostHog/posthog/pull/141667) feat(signals): leave records emission skips out of the filter preview
  - [#141292](https://github.com/PostHog/posthog/pull/141292) feat(marketing-analytics): judge recommendations by posthog conversions
  - [#141666](https://github.com/PostHog/posthog/pull/141666) feat(signals): preview a source filter with unsaved team scope
  - [#139762](https://github.com/PostHog/posthog/pull/139762) feat(warehouse): remove stale synced person properties
  - [#141790](https://github.com/PostHog/posthog/pull/141790) fix(workflows): drop delivery_rate from the infrastructure health api
  - [#128558](https://github.com/PostHog/posthog/pull/128558) feat(experiments): filter shared metrics by creator, tags and type
  - [#141274](https://github.com/PostHog/posthog/pull/141274) feat(warehouse-suggestions): stop refreshes without deprecating a view
  - [#141574](https://github.com/PostHog/posthog/pull/141574) fix(mcp): keep the metric catalog answer for an hour
  - [#140706](https://github.com/PostHog/posthog/pull/140706) fix(mcp): restore the warehouse health tool and fix guessed tool names
  - [#140768](https://github.com/PostHog/posthog/pull/140768) fix(data-warehouse): show webhook tables whose events are dropped
  - [#142047](https://github.com/PostHog/posthog/pull/142047) feat(notebooks): add multi-select dropdowns to notebook apps
  - [#141969](https://github.com/PostHog/posthog/pull/141969) fix(aio): cap the events query-llm-trace reads on large traces
  - [#140720](https://github.com/PostHog/posthog/pull/140720) feat(aio): support project keys for datasets, evaluations, and scores
  - [#142117](https://github.com/PostHog/posthog/pull/142117) feat(signals): filter a report's artefacts by type

- [4f4d0f70c79](https://github.com/PostHog/posthog/commit/4f4d0f70c7921500da7004d83c5dab29cdad44be) feat(error-tracking): add error tracking alerts to the alerts platform — Thanks @rafaeelaudibert!
- [4f4d0f70c79](https://github.com/PostHog/posthog/commit/4f4d0f70c7921500da7004d83c5dab29cdad44be) feat(replay-vision): accept a scanner scope on the API — Thanks @rafaeelaudibert!
- [4f4d0f70c79](https://github.com/PostHog/posthog/commit/4f4d0f70c7921500da7004d83c5dab29cdad44be) feat(workflows): import bounces, complaints, unsubscribes and lists from mailgun — Thanks @rafaeelaudibert!
- [318fd3af3cd](https://github.com/PostHog/posthog/commit/318fd3af3cd1d4748506b37c1c0a1a4a32ccfa0b) `schema pull` and `endpoints pull` now write only inside the project, and hog won't write through a `posthog.json` link. `error-tracking` commands refuse folders in `errorTracking.sources` outside the project, and never open a sourcemap outside the selected paths. Pass a folder outside the project on the command line. — Thanks @rafaeelaudibert!
- [4f4d0f70c79](https://github.com/PostHog/posthog/commit/4f4d0f70c7921500da7004d83c5dab29cdad44be) feat(aeo): filter ai visibility by a date range — Thanks @rafaeelaudibert!
- [4f4d0f70c79](https://github.com/PostHog/posthog/commit/4f4d0f70c7921500da7004d83c5dab29cdad44be) feat(messaging): schedule a send up to 7 days ahead behind a flag — Thanks @rafaeelaudibert!
- [4f4d0f70c79](https://github.com/PostHog/posthog/commit/4f4d0f70c7921500da7004d83c5dab29cdad44be) feat(workflows): import suppressions and streams from postmark — Thanks @rafaeelaudibert!
- [4f4d0f70c79](https://github.com/PostHog/posthog/commit/4f4d0f70c7921500da7004d83c5dab29cdad44be) chore(cli): give hog the typescript compiler api — Thanks @rafaeelaudibert!
- [4f4d0f70c79](https://github.com/PostHog/posthog/commit/4f4d0f70c7921500da7004d83c5dab29cdad44be) `hog error-tracking inject` now rewrites bundles and sourcemaps in hog-worker, a Rust program that ships next to hog. The files it writes are the same, and a large build takes far less time and memory. — Thanks @rafaeelaudibert!
- [4f4d0f70c79](https://github.com/PostHog/posthog/commit/4f4d0f70c7921500da7004d83c5dab29cdad44be) feat(alerts): store new insight alert destinations as rows only — Thanks @rafaeelaudibert!
- [4f4d0f70c79](https://github.com/PostHog/posthog/commit/4f4d0f70c7921500da7004d83c5dab29cdad44be) feat(dashboards): read the first screen through cached_tiles on first load — Thanks @rafaeelaudibert!
- [4f4d0f70c79](https://github.com/PostHog/posthog/commit/4f4d0f70c7921500da7004d83c5dab29cdad44be) hog's usage events now say how hog was installed, such as Homebrew, the install script, a global npm install, `npx` or a project dependency. They never include the path. — Thanks @rafaeelaudibert!
- [4f4d0f70c79](https://github.com/PostHog/posthog/commit/4f4d0f70c7921500da7004d83c5dab29cdad44be) fix(alerts): write moved insight alert edits to the platform copy only — Thanks @rafaeelaudibert!
- [4f4d0f70c79](https://github.com/PostHog/posthog/commit/4f4d0f70c7921500da7004d83c5dab29cdad44be) chore(aio): remove offline evaluations feature flag — Thanks @rafaeelaudibert!
- [4f4d0f70c79](https://github.com/PostHog/posthog/commit/4f4d0f70c7921500da7004d83c5dab29cdad44be) feat(error-tracking): add an issue tag rules api — Thanks @rafaeelaudibert!
- [4f4d0f70c79](https://github.com/PostHog/posthog/commit/4f4d0f70c7921500da7004d83c5dab29cdad44be) feat(workflows): add MCP tools for workflow email sends and recipient activity — Thanks @rafaeelaudibert!
- [f93c5eaea94](https://github.com/PostHog/posthog/commit/f93c5eaea94205462272f7e2686f675a0585af59) Links to an OAuth application can now point to its own settings page, where its provisioning review lives. — Thanks @rafaeelaudibert!

## 0.1.0 — 2026-11-19

### Minor changes

- [579cf33c81a](https://github.com/PostHog/posthog/commit/579cf33c81a9cee95f035cbe5decbf98c1549715) Ship hog as a binary for macOS, Linux and Windows, with install scripts, the `hog` npm package and a Homebrew formula. — Thanks @rafaeelaudibert!

### Patch changes

- [0e1005fae6b](https://github.com/PostHog/posthog/commit/0e1005fae6bef0da7cee7a02841ab0d83242e709) feat(messaging): send a sandbox code send that sets from or reply_to — Thanks @Silthus!
