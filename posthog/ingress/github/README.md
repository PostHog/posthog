# GitHub

Deliveries from the GitHub Apps PostHog runs.

## Headers

- `X-Hub-Signature-256` carries the signature.
- `X-GitHub-Delivery` carries the delivery id.
- `X-GitHub-Event` carries the event type.

## Signature scheme

HMAC-SHA256 over the raw body, hex encoded, with the prefix `sha256=`.
GitHub sends no timestamp, so there is no replay window.

## Delivery id and event type

Both come from headers, never from the body.
A request without `X-GitHub-Delivery` gets no delivery id and skips dedup.
The payload's `installation.id` goes into the delivery context as `installation_id`.

## Apps and secrets

Two apps share this incarnation, each subscribed to its own event types in GitHub.

- `posthog`, the customer-facing App. Its secret is `GITHUB_WEBHOOK_SECRET`, a Django setting.
- `stamphog`, the review App. Its secret is `STAMPHOG_GITHUB_APP_WEBHOOK_SECRET`, held as a Django setting because it is instance-wide infrastructure.

Both secrets are read from the credentials service first.
A secret that the service does not hold comes from its setting, and with the service off only the setting is read.
Each read is cached for five minutes, so a rotated secret reaches each process within five minutes.
When the service cannot answer, the delivery gets 503, so GitHub can send it again.

A consumer registers against an app name, so the two apps share no consumers.

Each region runs its own `posthog` App, with its own webhook URL and its own secret.
GitHub already delivers an installation's events to the region that holds it.
The `stamphog` App is one App, and one region serves its endpoint.

## Quirks

The status codes are the defaults: 403 on a bad signature, 500 when unconfigured, 202 on success.
The installation lifecycle is a core consumer rather than a product one, because it keeps PostHog's own integration rows in step with GitHub.
A GitHub delivery is never forwarded to the other region, so no consumer here declares `ownership`.
The other region verifies against its own App's secret, so it would answer a replayed delivery 403 and count it as an invalid signature.
An installation this region does not hold is an installation this region never receives deliveries for.
See [Regional forwarding](../README.md#regional-forwarding) for the lane the providers with one callback URL use.

## Consumers

- `posthog/ingress/github/provider.py` registers `installation_lifecycle` and `installation_repositories` on the `posthog` app.
- `products/{commands,conversations,error_tracking,knowledge_writer,review_hog,signals,stamphog,tasks,visual_review,workflows}/backend/webhook_consumers.py` register the product consumers on the `posthog` app.
- `products/stamphog/backend/webhook_consumers.py` registers `stamphog_review`, `stamphog_reviewer_routing` and `stamphog_broadcast_request_pull_requests` on the `stamphog` app.

The Error Tracking consumer handles opened and edited issues and pull requests from repository owners, members, and collaborators.
It scans descriptions for direct issue links and fingerprint permalinks on the configured PostHog site, then queues team-scoped tasks.
Repeated links and deliveries reuse an existing reference.
Removing a link from a later description does not remove the reference.

The commands consumer reads `@posthog <command>` lines in new pull request comments from repository owners, members and collaborators, and queues one task per command.
The task checks the commenter's write access with GitHub and their linked PostHog account before any command runs.
See `products/commands/README.md`.

The Signals consumer counts a new pull request comment from a person as activity on a pull request that a project links to an inbox report, so the inactivity sweep leaves that report open.
It ignores comments from bots, and it writes inside the request under a statement timeout.

The two `stamphog_broadcast_request_*` consumers keep a request for a person to review in step with its pull request.
The `stamphog` app's closes and review requests, and the `posthog` app's submitted and dismissed reviews, each queue one task.
A push, a reopen or a base retarget is refreshed by `stamphog_review`'s task once it decided whether Stamphog reviews the new head, because a request reads a head with no run as one that no review is coming for.
The `stamphog` app gets no review events, so a person's approval arrives through the `posthog` app.
The task refreshes every active request for that repository and pull request number, in each project that has one, and reads the state from GitHub with the stamphog token.
A delivery from the `posthog` app carries the wrong installation for stamphog, so that task matches on the repository alone.

The Visual Review consumer reads pushes to a repository's default branch and queues one task per project whose Visual Review repo follows that repository with its baseline ledger on.
The push is only a signal: the task reads the new commits from GitHub, and a periodic task moves the same ledgers when a push is lost.
Each project's task reads GitHub through that project's own integration, so the consumer matches projects by repository id and needs no installation lookup.

### Picking the project

One installation can link to several projects in a region, so `installation.id` never names one project.
A consumer picks its projects in one of two shapes.
A consumer that needs the teams behind a delivery's installation calls `installation_integrations()` or `installation_team_ids()` from `posthog/github/installations.py`, never its own `Integration` query.

**Subscriptions.**
Deliver the event to every project that has its own row for the repository, for example a workflow, a loop trigger, an issue link, or a monitored repository.
Each project set up that row, so each project gets the event.
`installation_team_ids` gives the candidate projects.
Filter them by the product's own row before you act.

**Single owner.**
Some products act as one voice on a repository or pull request: they post the review, approve, or push fixes.
Such a product needs exactly one project per repository.
Enforce this with a unique constraint across projects on (installation id, repository), as `StamphogRepoConfig` does.
Then find the owner through that row.

Never pick a project by order.
The first or lowest-id project on an installation depends on when the projects connected, not on which project should get the event.
The `github-installation-first-team` semgrep rule flags this pattern.

The [Endpoints table](../README.md#endpoints) lists the consumer names per event type.
PR analytics shared by those consumers live in `posthog/github/`, see its README.
