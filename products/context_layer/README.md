# Context layer

An org-wide Markdown wiki in a Git repository, hosted by PostHog, mounted into agent sandboxes, and maintained by nightly dreaming agents. Specified in RFC 1233.

## Store

Each organization gets one Git repo of Markdown, serialized as a `git bundle` in PostHog object storage:

- Bundle location: `context_layer/<organization_id>/bundles/<head_sha>.bundle` (`OBJECT_STORAGE_*` settings).
- Head pointer: `ContextLayerConfig.head_sha` in Postgres, updated with a compare-and-swap so a lost race is explicit. The bundle for the new head is uploaded before the CAS, so a failed CAS never leaves a dangling pointer.
- Writer lock: `context_layer:repo:<organization_id>` in Redis (`SET NX PX 60000`, heartbeat renewal every 20s), so a crashed writer frees the org within a minute.
- Writer protocol (every writer, no exceptions): acquire lock, download bundle, clone to tmp, apply commits, lint, upload new bundle, CAS head, release. On CAS failure: re-pull, retry once, then surface the error.

## Who can read it

Anyone in the organization.
The wiki does not model per-project access: a page synthesized from a restricted project is readable by an organization member who cannot open that project, and the sandbox mount follows the same rule.

That is a deliberate first step, not an oversight.
Enablement used to refuse any organization with a restricted project, which locked out the organizations most likely to want this, and gating the wiki properly needs per-page provenance rather than a path rule, because `org/`, `areas/`, and `decisions/` pages synthesize across projects.
[PROVENANCE.md](PROVENANCE.md) designs that.

Until it exists, treat the wiki as organization-wide reference material, and do not enable it for an organization whose project restrictions carry real separation.

## Default structure

Scaffolded at enablement and enforced by the linter (`backend/repo_lint.py`, also copied into the repo as `scripts/lint`):

```text
AGENTS.md            server-owned map of the wiki + usage guardrails
CLAUDE.md            symlink -> AGENTS.md, for Claude-native harnesses
org/                 mission, ICP, personas, teams, business model
areas/<area>.md      one hub page per product area
decisions/<date>-<slug>.md   product decisions: what, why, who, source
projects/<project-id>/overview.md              project identity and context
projects/<project-id>/spaces/<slug>.md         one page per Desktop Space (frontmatter: team_id, channel_id, and the goals/reading/watching lists the Context page renders)
projects/<project-id>/slack-channels/<id>.md   one page per Slack channel, named by its Slack channel id (frontmatter: team_id, slack_workspace_id)
scripts/lint         the structure linter (also run server-side at land)
scripts/publish      the server-owned publishing client
```

The root file is AGENTS.md because the layer must work for every model and harness; the CLAUDE.md symlink covers Claude-native tooling.

The `goals`, `reading`, and `watching` frontmatter lists are checked against the schema the Desktop Context page reads (`products/desktop/packages/core/src/canvas/contextDocument.ts`).
The linter is stdlib-only, so it reads a strict subset of YAML: block lists and mappings, one-line plain or quoted text, and `|` literal blocks.
Anything outside that subset, an unknown key, or a value of the wrong type rejects the commit with the path of the offending field.

During enablement, malformed wiki-link brackets in legacy Space context are encoded as readable HTML entities instead of blocking setup. The imported page includes a note asking the dreaming agent to review and repair those links. Later wiki edits still pass through the strict structure linter.

Enablement and nightly reconciliation also migrate legacy `channels/*.md` pages into their public Space's project directory.
The migration preserves the page content, adds `team_id`, and updates wiki links to the moved pages.
It stops without publishing if a channel cannot be resolved, a destination already exists, or a path uses a symlink.
Resolve those conflicts before retrying reconciliation. Existing pages are never overwritten.

## Dreaming

A nightly Temporal coordinator (`context-layer-dream-coordinator`, between 03:02 and 03:32 UTC) dispatches one cloud task per enabled organization using GPT-5.6 Sol with high reasoning. Each tick dispatches up to 1,000 due organizations, least-recently-dreamt first. Before dispatch, deterministic reconciliation creates a project-scoped page for every public Space and regenerates the project and Space indexes. The run is tool-only: it has no shell and cannot write local files, and it reads and edits the wiki only through the `task-context-wiki-dream-*` MCP tools. Its edits stay in a server-side draft (`DreamDraftPage`) that only its own reads see, and publishing lints the draft and lands it on a dated `dream/<YYYY-MM-DD>` branch as one two-parent merge commit (`dream: <date>`): `git log --merges` lists the dreams, and `git revert -m 1` undoes a whole night. A staged page that someone else changed after the dream read it fails the publish, as a merge conflict would. Its token carries `internal_run:write`, so it is minted without `task:write` and `inbox:write`, and the dream tools also check that the token belongs to the organization's running dream. The run prompt carries the activity windows and the latest dream summaries. The skills live in `products/context_layer/skills/` and source context from completed tasks and loops, and merged PRs. Activity pagination follows cursors until the window or budget is exhausted: up to 100 newest items total per Space across channel-scoped sources, and 100 per organization-wide source. Each run also rechecks completed tasks from the previous seven days so work that finishes after an earlier review is not lost behind the incremental cursor. A first dream includes empty public Space pages in its scan and fills them only when their channels have qualifying activity in the seed window. Dream branches may change sourced content pages only; the server rejects changes to repository instructions, generated indexes, scripts, or Space paths. A per-org failure streak pauses a lane after repeated dispatch failures (`ContextLayerConfig.dreaming_paused`).

The Desktop context page reads the same history back: `GET context_layer/dreams/` returns the active dreaming task and lists the landed runs (subject, summary, page-change counts), while `GET context_layer/dreams/<sha>/` returns one run's per-file unified patches. Landed runs are derived from merge commits at request time and cached per head sha; active task state stays live.
