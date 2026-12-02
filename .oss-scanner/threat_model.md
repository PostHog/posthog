# PostHog threat model

This file tells Anthropic's OSS Scanner what matters in this repository and how to rate a finding.
The repository has its own security guidance, and that guidance is the catalog of bug classes to look for:

- `.agents/security.md`: the rules for auth, secrets, injection, outbound requests and the Content Security Policy.
- `.agents/skills/security-audit/SKILL.md`: the bug classes that recur in this codebase, with examples.
- `.semgrep/rules/security/`: the patterns that CI enforces. A `# nosemgrep` comment marks a reviewed exception. Report one only when its stated reason is wrong.

Where one of those files and this file disagree on what to report or how to rate it, this file wins.

## What this project does and where untrusted input enters

PostHog is a multi-tenant product analytics platform: product and web analytics, session replay, feature flags, experiments, surveys, error tracking, a data warehouse, data pipelines (CDP), workflows and messaging, LLM observability, and AI agents.
PostHog Cloud (US and EU) runs this code for many organizations.
Others self-host it.

Main parts of the repository:

- `posthog/`, `ee/`, `products/*/backend/`: the Django and DRF application. PostgreSQL holds organizations, projects (called teams in code), users and configuration. ClickHouse holds events, persons, sessions and recordings. `ee/` has a different license but ships in PostHog Cloud and is in scope.
- `posthog/hogql/`, `common/hogvm/`: HogQL (a SQL dialect compiled to ClickHouse SQL) and Hog (a language with Python, TypeScript and Rust virtual machines). Customers write both.
- `nodejs/`: event ingestion, the CDP (customer-written Hog functions and destinations), session replay ingestion, and workflows.
- `rust/`: capture (the public ingestion endpoint), feature flag evaluation, error tracking symbolication (cymbal), property definitions, person services and other workers.
- `posthog/temporal/`, `products/data_warehouse/`, `products/batch_exports/`: Temporal workers that import from and export to customer-supplied databases, warehouses, buckets and SaaS APIs.
- `services/`: the MCP server, the agent proxy, the OAuth proxy, the credentials service and the Stripe app.
- `products/tasks/`, `packages/agent/`: agents that run in sandboxes and work on customer repositories.
- `products/streamlit_apps/`, `products/canvas/`: customer-written apps and generated pages that PostHog hosts.
- `frontend/`, `products/*/frontend/`: the React application, the toolbar (runs inside customers' websites), and the pages for shared and exported resources.
- `common/replay-headless/`, `Dockerfile.recording-rasterizer`, and the exporter: headless browsers that render customer content on the server.
- `livestream/`, `cli/`, `products/desktop/`, `clickhouse-udfs/`, `funnel-udf/`: the live events service, the command-line tool, the desktop app, and functions that run inside ClickHouse.

Who is trusted:

- Anonymous: anyone who sends events, calls the flags endpoint, opens a shared dashboard, insight, recording or notebook, or uses signup, login, password reset, invite, 2FA, SSO, SAML, SCIM and OAuth endpoints. Signup on PostHog Cloud is open, so an attacker always has an organization of their own.
- Organization members: organization levels (member, admin, owner) plus project-level and resource-level access control (`posthog/rbac/`, `ee/api/rbac/`). A finding is a member who does what only a higher level, another project or another organization can do.
- Credentials: session cookies, personal API keys with scopes and optional project or organization limits, project secret API keys, OAuth access tokens, sharing tokens, and the public project token (`phc_...`). The project token is public by design. Every other credential must stay inside its scopes, project and organization.
- Identity providers: an organization's SSO, SAML or SCIM configuration is trusted for that organization's users and verified domains only. It must never authenticate or change a user of another organization.
- Internal services: they authenticate to each other with shared secrets or signed service tokens. A customer, a customer's code or a sandbox must never obtain or replay one.
- Trusted: PostHog staff users (`is_staff`, Django admin, impersonation) and the operator of a self-hosted instance.

Where untrusted input enters:

- Capture endpoints (`/e`, `/i/v0/e`, `/batch`, `/s`, error tracking, logs and LLM event intake). They need no authentication by design. The server stores the payload and later shows it to project members in the app, in exports and in emails. It also passes the payload to customer Hog functions and to LLM prompts.
- The flags endpoints (`/flags`, `/decide`) and the remote config endpoints.
- The REST API under `/api/`, where `posthog/api/routing.py` scopes nested routes to a project or organization, and the query API, which accepts HogQL and query JSON from any member or API key with query access.
- Shared and exported resources (`posthog/api/sharing.py`, `/shared/`, `/embedded/`, `/exporter`).
- Customer-written code and templates: Hog functions, transformations, workflows, HogQL, SQL in the data warehouse, hosted apps, survey and message content, notebook and dashboard text.
- Customer-supplied connection details: warehouse sources, batch export destinations, webhooks, integrations, OAuth apps (including dynamic client registration), SAML and SCIM configuration, and proxy domains.
- Inbound webhooks and callbacks from third parties, and uploaded files (source maps, symbol sets, images, CSV).
- Content that a headless browser renders: dashboards and insights for exports and subscriptions, recordings, and heatmap screenshots of customer-chosen URLs.
- Content that reaches an LLM: events, recordings, tickets, documents, repository content, tool outputs and MCP tool calls.
- `postMessage` and URL parameters handled by the toolbar and by embedded pages on customers' websites.
- Pull requests from forks, which GitHub Actions workflows in `.github/` build and test.

Which listeners face the internet:

- A production deployment exposes the Django web server, capture, the flags service, the live events service and the MCP server.
- The Node CDP API, the Node ingestion server, PersonHog gRPC, ClickHouse, Kafka, Redis, PostgreSQL and Temporal are for traffic inside the cluster.
- An internal listener that needs no authentication is not a finding. Report a path that lets an outside request reach one: an SSRF, a proxy route, a headless browser, a customer Hog function or a sandbox. Report an internal endpoint when a less trusted service can make it act on a project that the caller chooses.

## Components that matter most / least

Most:

- Tenant isolation. `team_id` scoping is the primary boundary. Every object ID, slug, UUID or token from a request must resolve inside the caller's project or organization, on every viewset method, `@action`, bulk endpoint, export path, Temporal activity and agent tool. Serializer foreign keys that DRF generates without a project-scoped queryset are a recurring source of bugs.
- Authentication and authorization: `posthog/auth.py`, `posthog/permissions.py`, `posthog/api/routing.py`, `posthog/rbac/`, API key scopes, OAuth (`posthog/api/oauth/`), SSO, SAML, SCIM, 2FA, passkeys, invites, password reset, email verification, sessions, and impersonation limits. Treat each HTTP method and each `@action` as its own endpoint.
- HogQL and the query layer: a customer query must never read another project's rows, system tables, or columns the caller cannot access, and must never reach ClickHouse table functions that read files or URLs. The same rule applies to every other engine that runs customer SQL.
- The Hog virtual machines and the CDP: customer code must stay inside the VM, inside its project, inside its resource limits and inside the outbound request rules.
- Outbound requests to customer-chosen hosts (warehouse sources, batch exports, webhooks, integrations, image and URL fetches). The controls are `posthog/security/url_validation.py` for Python and `nodejs/src/common/utils/request.ts` for Node. Server-side decrypted credentials must never go to a host the customer does not own. One configuration object that holds both a customer-writable URL and a stored secret is the usual shape of that bug.
- Headless rendering. A page that the server renders must not reach internal services, read another project's data, or run with a credential broader than the one resource it renders.
- Hosted customer code and agent sandboxes. Code in a sandbox must not reach the host, other tenants or internal services. A credential that a sandbox receives must be limited to the task and the project.
- Stored secrets: integration credentials, warehouse and export credentials, API keys, OAuth tokens, signing keys and encryption keys. Each key must serve one purpose.
- Deserialization and caches. Data that a customer controls must never reach `pickle` or another unsafe loader, and a cache key must include the project when the value is project data.
- Parsers of uploaded files: source maps, symbol sets, images and archives.
- Rendering of event data and customer content in the app, in shared and exported pages, in emails and in exports.
- The toolbar and other code that runs in customers' origins.
- AI agents and the MCP server: each tool call must enforce the end user's own authorization, and untrusted content in the model context must not cause data egress or a side effect that the user did not confirm.
- The activity log. An attacker must not be able to suppress or falsify the record of who did what, with which credential.
- Workflows in `.github/` that a pull request from a fork can trigger, and workflows that publish a package, an image or a release.
- Security-relevant defaults in `posthog/settings/` that PostHog Cloud runs with.

Least:

- Tests, fixtures, Storybook stories, demo data generators, benchmarks, and developer tooling (`tools/`, and the scripts in `bin/` that no deployment runs). The entrypoints in `bin/`, such as `bin/docker-server`, `bin/docker-worker-celery` and `bin/migrate`, are production code.
- Code that no route, task, consumer, workflow or command can reach, and code behind `DEBUG`, `TEST` or `E2E_TESTING` settings, unless a production deployment can enable that code by accident. Code behind a feature flag that is off is not in this group: see "Latent code" below.
- `docs/` and other generated or published documentation content.
- The client SDKs and the AI gateway. They live in other repositories. The gateway's callers in this repository, such as `posthog/llm/gateway_client.py`, are in scope.

## How to exercise it

The checkout is at `/src`.
The image has the Python environment (`/src/.venv`), the Node workspace dependencies, and the Rust crates that the workspace needs, all fetched in advance.
There is no network.

Run the application:

- `posthog-app start` runs PostHog from `/src` the way the hobby deploy runs it: the settings in `.env.services`, then `bin/migrate` and `bin/docker-server`. It starts PostgreSQL, Redis and ClickHouse first. The web server is at `http://localhost:8000`. Logs are in `/var/log/posthog`.
- The first start in a new container applies every database migration. That takes about 30 minutes. Later starts take about 3 minutes. Start it early and read the source while it runs.
- `posthog-app user` creates an organization, a project, a user and a personal API key. It prints the project token and the key.
- A tenant-isolation reproducer needs a second organization. Open signup is off in this deployment mode, so create it in `posthog-app run python manage.py shell` with `User.objects.bootstrap("Org B", "b@example.com", "<password>", first_name="B")`. It returns the organization, the project and the user. Log in with `POST /api/login/`.
- `posthog-app start <service>...` also starts the named services. `posthog-app start --all` starts all of them. `posthog-app status` shows what runs. The services are:
  - `capture`: the Rust capture service at `http://localhost:3000` (for example `POST /i/v0/e/`).
  - `flags`: the Rust feature flags service at `http://localhost:3001` (for example `POST /flags?v=2`).
  - `ingestion`: the Rust ingestion consumers, the Node ingestion processors they feed, and the PersonHog services that persons are written through (with etcd). It moves events from Kafka to ClickHouse. Start it together with `web` and `worker`, not after them: they read the person write path when they start.
  - `plugins`: the Node server with the CDP API at `http://localhost:6738`.
  - `worker`: the Celery worker and scheduler.
  - `kafka`: a Redpanda broker at `localhost:9092`. `capture`, `ingestion` and `plugins` start it.
  - `personhog`: the PersonHog replica and router (gRPC at `localhost:50052`). It always starts with the web server.
- All services together use about 7 GB of the 8 GB of memory. Start only the services that a reproducer needs.
- The Rust services are debug builds in `/src/rust/target/debug`. After an edit, run `cd /src/rust && cargo build --offline --bin <name>`. The Node services run from `/src/nodejs/dist`. After an edit, run `cd /src/nodejs && pnpm build`.
- `posthog-app run <command>` runs a command with the application settings, for example `posthog-app run python manage.py shell`. `posthog-app stop` stops the application.
- Edits under `/src` take effect after `posthog-app stop` and `posthog-app start`, so you can test a patch.
- The image has no frontend build. The API and the server-rendered pages work, and the React application does not load. Read `frontend/` as source.
- Temporal, object storage, session replay ingestion, the headless browsers, the sandboxes and the other Rust services do not run. Batch exports, warehouse imports, exports and recording playback cannot be driven end to end. When a path needs one of them, say so in the report and show the data flow in the source.

Deployment modes:

- `posthog-app` runs the self-hosted mode. `is_cloud()` in `posthog/cloud_utils.py` is false, and the instance has no license. Code that is gated on PostHog Cloud does not run, and plan features such as access control, SAML, SCIM and SSO enforcement are off.
- PostHog Cloud is the reference deployment, so audit those paths too. Exercise them in a test: `@override_settings(CLOUD_DEPLOYMENT="US")` or `with self.is_cloud(True):` turns the Cloud paths on, and `organization.available_product_features` turns a plan feature on (see `create_organization_with_features` in `posthog/test/base.py`).
- State in each report which mode the reproduction used.

Run the tests:

- `posthog-test-services start` starts PostgreSQL, Redis and ClickHouse without the application. `posthog-test-services stop` stops them. `posthog-test-services status` shows what runs.
- Python: `pytest path/to/test_file.py::TestClass::test_name` from `/src`. The first database-backed run creates the test database, which takes about 20 minutes. Later runs reuse it. Do not pass `--create-db`.
- Write reproducers as tests on the existing bases in `posthog/test/base.py` (`APIBaseTest`, `ClickhouseTestMixin`, `BaseTest`). `APIBaseTest` gives an organization, a project and a logged-in user. Create a second organization and project in the test to show a tenant crossover.
- HogQL: `posthog/hogql/test/` and `posthog/hogql/printer/test/` show how to print and execute queries.
- Hog VM: `common/hogvm/python/test/` (pytest) and `common/hogvm/typescript/` (`pnpm jest`). Both need no services.
- Node: `cd /src/nodejs && pnpm jest src/path/to/file.test.ts`.
- Rust: `cd /src/rust && cargo test --offline -p <crate>`. Start with `capture`, `feature-flags` and `cymbal`. The first build of a crate compiles its dependencies, which is slow on a small machine.
- Tests mock outbound HTTP, Kafka producers and third-party APIs, so nothing must leave the container.

## How we rate severity

Severity grades the impact of a finding if the finding is real.
Confidence grades how sure you are that it is real.
Keep the two apart: a Low can have confidence 5, and a Critical can have confidence 3.

- Rate a finding by what an attacker reaches, with the lowest position that works.
- Treat PostHog Cloud as the reference deployment. This scan is for the code that PostHog Cloud runs. Report a finding that applies only to self-hosted instances only when it is Critical on such an instance, and say that PostHog Cloud is not affected.
- When the repository does not show how sensitive a value is, rate its worst plausible content. A secret that leaves the server is a credential unless the code proves that the value is public. The same rule applies to a destination, a permission or a trigger that you cannot see. Lower the confidence for what you cannot see, never the severity.
- Before you drop a finding because the actor is the owner of a credential, test it again with a thief who holds that credential: a leaked key, or a token that a prompt injection sent out of a sandbox.

The levels:

- Critical: remote code execution without authentication; read or write of another organization's data from an anonymous position or from a new account; account takeover that needs no action from the victim; authentication bypass; an identity provider configuration of one organization that logs in a user of another; SQL or HogQL injection that reaches other tenants' data; escape from the Hog VM, a hosted app or an agent sandbox to the host; disclosure of a secret that gives access across tenants or to the whole instance, such as a signing key, an encryption key, an internal service secret or another tenant's stored credentials; a pull request from a fork that reaches CI secrets or publishes an artifact; indirect prompt injection that causes a destructive cross-tenant tool call without user confirmation.
- High: remote code execution with authentication; a member, API key or OAuth token that crosses its project, organization or scopes; a sharing token that reads more than the resource it shares; privilege escalation inside an organization (member to admin, bypass of project or resource access control); account takeover that needs one click from the victim; 2FA or SSO enforcement bypass; stored XSS that anonymous event data can plant in a logged-in user's session and that runs under the Content Security Policy in `CSPMiddleware`; script injection through the toolbar into a customer's website; a path that sends stored credentials to an attacker-chosen host; a headless render or a sandbox that reads internal services or another project's data; an agent tool that accepts another tenant's IDs; SQL injection limited to the caller's own tenant.
- Medium: stored XSS that needs a project member to plant it; markup injection that the Content Security Policy stops from running script; SSRF that reaches internal services from a path that does not use the outbound request controls; sensitive data shown to members of the same organization who lack access; CSRF on an important state change; a secret with reach inside one project in logs, error reports or API responses; denial of service that one cheap anonymous request can cause; one cheap authenticated request that degrades the service for other tenants, such as customer code that escapes the Hog VM resource limits.
- Low: reflected XSS that needs unusual user interaction; open redirect; verbose errors; suppression or falsification of an activity log record; bypass of a plan limit or quota with no effect on other tenants; a defense-in-depth gap (see below).

A status-code or timing difference that lets a caller enumerate another tenant's objects with sequential IDs is a finding.
Rate it one level below the read it would enable.

Defense-in-depth gaps.
A finding does not need an end-to-end exploit.
Report it as Low when all of these are true:

- The code does what the report says.
- A concrete scenario exists: an actor or a failure, the exact input, and the wrong outcome. A leaked credential, an insider, a prompt-injected agent and an operator's mistake are all valid actors.
- The path is reachable.
- Another control still stops the loss. Name that control in the report.

Examples: a check that fails open, a missing limit that lets one caller use up a resource that tenants share, an oracle that tells which IDs exist, and a security record that an attacker can suppress.
Rate the finding above Low when you can also write a concrete exploit.

Latent code.
A path that exists but is not live yet is in scope: a feature flag that is off, a registry that is still empty, a caller that is not wired up.
Start the summary with `Latent:`, name what turns the path on, and rate the severity it will have when live.

Confidence, from 1 to 5:

- 5: you traced the path end to end and ran it.
- 4: you verified the code path, and one fact about the environment is not visible in the repository.
- 3: the code reads clearly, and reachability or impact depends on a fact that you did not verify.
- Do not report a finding with a confidence below 3.

## Anything to leave alone

- Fake, spammed or forged events and persons. Capture needs no authentication and the project token is public. Report these only when they reach another project's data, a logged-in user's session, or server-side code.
- Denial of service through volume alone. A missing rate limit is a finding only where it defeats an authentication control, such as 2FA codes, password reset or login, or where it meets the defense-in-depth rule above.
- Raw SSRF to internal addresses or cloud metadata from code that goes through the outbound request controls. PostHog Cloud also sends that traffic through a filtering proxy. Report paths that skip those controls, paths that trust the response of an attacker-controlled server, and paths in workers that have direct egress.
- Actions of a verified staff user in Django admin or during impersonation. Report these only when a non-staff user reaches them or when impersonation exceeds its documented limits.
- What an organization owner or admin can do to their own organization, and what the operator of a self-hosted instance can configure. An insecure default is in scope when PostHog Cloud also runs with it.
- Prompt injection that only changes an agent's tone, quality or refusals, without data egress, an unauthorized action or a privilege change.
- Vulnerable dependencies and vendored third-party code, when no PostHog route, task, consumer or page reaches the vulnerable part.
- Missing security headers and missing cookie flags without an exploit chain.
- Self-XSS, clickjacking on pages with no sensitive action, and reports that need a compromised browser or device.
- Proposals to add validation, logging or monitoring without a specific bypass or scenario, and a dangerous function that only ever receives a constant.

Behavior that is by design:

- The project token (`phc_...`) is public. Anyone who has it can send events and evaluate feature flags for any distinct ID.
- A sharing link gives its resource to anyone who holds the link, without a login. Report a link that reads more than its resource, and a link that still works after the owner turns sharing off.
- OAuth dynamic client registration is open to anyone. The consent screen is the control. Report a client that gets a token or a scope that the user did not approve.
- A personal API key acts as its user, inside its scopes and its project or organization limits. A key with no limits reaches every organization of that user.
- A project member or an API key with query access can read all event and person data of that project through HogQL.
- A customer's Hog function, destination or batch export sends that project's data to any external host that the customer chooses.
- A staff user can impersonate a customer's user.

Choices of this image and defaults of the self-hosted deploy.
PostHog Cloud runs with none of them.
Do not report them, and use one as a step only in a finding that is Critical on a self-hosted instance:

- The development ClickHouse users, the `posthog` PostgreSQL superuser and its password, Redis and Kafka without authentication, and the durability settings that the build turns off.
- The credentials and settings in `.env.services` and in the docker compose files, which the self-hosted deploy also uses, and the development defaults that the application uses when a secret is not set.
- Services that listen on all interfaces of the container.
- The empty `frontend/dist` pages and the debug builds of the Rust services.

A default secret is a finding only when PostHog Cloud can start with it and nothing stops the start.

## How reports should be grouped

Send one report per root cause.
When one missing check affects several routes, actions or services, list all of them in the same report.
Mark what you ran and what you read from the source.
