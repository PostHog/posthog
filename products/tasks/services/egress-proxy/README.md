# Agent egress

The regional proxy verifies run capabilities against the Tasks registry.
The relay forwards HTTP requests to one configured regional endpoint using mTLS.
The regional listener serves authenticated `GET /v1/probe` requests and an optional Git read adapter.
The probe returns 204 without contacting an upstream.
The probe rejects declared or streaming request bodies without waiting for their contents.
Tasks owns registration and capability issuance.
A development probe uses Tasks' Modal provisioning and an isolated relay sidecar. An opt-in observation mode runs the same probe on an existing Tasks VM. Agent traffic and upstream credentials still use their current paths.

## Probe a real development VM

`probe_agent_egress` runs synthetic requests for an active development TaskRun without repositories or an existing sandbox.
It requires `DEBUG=1` and `SANDBOX_PROVIDER=MODAL_DOCKER`. It does not start an agent or mint upstream credentials.

```text
Trusted controller -> Modal control API -> relay generates key and CSR
Trusted controller -> sign CSR -> register execution -> deliver guest capability
Guest -> private sidecar HTTP -> mTLS -> regional /v1/probe
Trusted controller -> renew lease / replace capability file -> revoke on exit
```

Build the relay image directly from this checkout using a development Modal app:

```bash
python products/tasks/services/egress-proxy/scripts/build_modal_relay.py --app agent-egress-dev --env <worker-environment>
```

Put the printed `im-...` ID in `relay_image_id` below. The build uses `Dockerfile.relay`; no local Go build or registry push is needed.
Use the Tasks worker's Modal workspace and environment. The script prints the selected environment before building; the worker's Modal credentials must be able to load the image ID.
Run the regional proxy and registry first, using development signing keys and an ephemeral client CA.
The CA key stays with the controller; the relay key stays in its sidecar.
The mounted verifier bundle must include the run's signing key.

Set `AGENT_EGRESS_PROBE_CONFIG_DIR` to a dedicated directory containing only probe configuration files, writable only by the worker operator. Keep certificate keys outside it.
Pass a JSON file from that directory to `python manage.py probe_agent_egress --config /path/to/probes/probe.json`:

```json
{
  "team_id": 1,
  "run_id": "00000000-0000-4000-8000-000000000001",
  "endpoint": "https://run-a.egress.example.com",
  "relay_image_id": "im-example",
  "server_ca_file": "/run/egress/server-ca.pem",
  "client_ca_file": "/run/egress/client-ca.pem",
  "client_ca_key_file": "/run/egress/client-ca-key.pem",
  "duration_seconds": 360,
  "concurrency": 16,
  "requests_per_round": 128
}
```

The main VM has an empty CIDR allowlist and can reach the sidecar over Modal's private bridge.
The sidecar allows the exact regional hostname on port 443; its admin listener stays on loopback.
The development-only `dev_proxy_ipv4` option instead allows one public `/32` and pins endpoint resolution to that address, for TCP test tunnels on other ports. This does not prove the production domain restriction.
Modal 1.6.4 supplies the VM sidecar memory-allocation API; the VM reserves 1 GiB for the relay.
This SDK defaults to the V2 backend unless configuration selects V1. The default also applies to ordinary Tasks sandboxes.

The controller renews the registration every ten seconds during requests and refreshes the capability every three minutes.
Each guest request reads the current capability file. Changing startup environment variables is unnecessary.
Authority or delivery failure stops renewal and revokes that execution. Process loss leaves the lease to expire; there is no direct-network fallback.
Replacement uses a fresh VM, relay key and execution. Expired executions cannot resume; old cleanup cannot revoke a replacement.
Snapshots and normal agent startup are refused in this profile. Filesystem restore and production certificate renewal need later integration.

DNS remains outside this route. The probe does not establish complete containment, production ingress, durable audit delivery or product-workflow compatibility.
Output contains status counts and sandbox/execution IDs. Proxy audit events still use the stdout contract below.

### Run the probe through Temporal

Start a development Tasks worker, then add `--temporal --task-queue <worker-queue>` to the probe command.
The worker needs the same configuration directory setting, file and certificate paths. Both command modes reject file access unless development probes are enabled, and reject paths or symlinks outside that directory. Configuration errors omit file contents. Private keys and capabilities never enter workflow history.
Ctrl+C cancels the workflow and requests cleanup. A rejected probe response fails the run without retrying it.

```text
Temporal workflow
  create or recover VM and relay -> enroll execution
  renew lease every 10s alongside probe requests
  on completion, cancellation or failure -> revoke execution -> destroy VM
```

Both command modes use the same lifecycle and persist an owner, execution, VM and sidecar IDs under `state.agent_egress_probe`.
Each activity reads that binding again. A restarted worker can renew a live lease; an expired execution needs a fresh VM and key.
Old cleanup targets its own execution and VM, leaving a replacement alone. An already-deleted VM counts as cleaned up; other cleanup failures remain retryable and do not replace the original workflow failure.
Revocation records its timestamp, initiating service and reason. Existing registrations have no invented audit history.

Enrollment retries within a fixed three-minute window. A stable provider name recovers the VM even if the worker died before saving its ID. Retries keep the relay key and running process; expired or revoked authority stays denied. Heartbeats let Temporal detect worker loss before the 30-second lease expires, though recovery still depends on a worker being available in time.
Retries reject changes to the registered configuration. They do not reload the running relay; changing certificates or settings requires a new execution.
The workflow or command runner owns terminal cleanup. A failed preparation attempt cannot tear down a successful retry.
Cleanup can find an unsaved VM by name. Cancellation markers expire after their enrollment deadline; requests past that deadline are rejected even after the marker is removed.
Workflow termination skips cleanup, so authority expires with the lease and the VM stops at its TTL.
The workflow sends synthetic probes and uses the same environment checks as the command.

### Probe the staging deployment

Run the same command from a trusted controller using the staging database, Modal credentials and sandbox signing key. A local database registration cannot authorize a request through a proxy reading the staging registry.

Staging requires `CLOUD_DEPLOYMENT=DEV`, `DEBUG=0`, `SANDBOX_PROVIDER=modal`, and `AGENT_EGRESS_STAGING_PROBE_RUN_ID` set to the one TaskRun being tested. Keep that setting on the probe controller only. Production deployments remain excluded, and normal Tasks launches do not enroll.

```text
Controller using staging DB -> existing enrollment / renewal / cleanup lifecycle
Synthetic VM -> isolated relay -> regional TCP ingress -> proxy -> staging registry
```

Use a dedicated active TaskRun with an eligible actor, no repositories and no sandbox. The configuration must name that run and its exact regional hostname. Staging rejects `sandbox_id` and `dev_proxy_ipv4`: each probe creates its own VM and uses the hostname's real network path. The existing ten-minute duration and request-concurrency limits still apply.

Mount the operator-owned configuration directory and CA material on the controller. The proxy must trust that client CA and the controller's public verification keys. Only the controller receives the client CA private key; only the relay holds its generated private key. Use an image visible in the controller's Modal environment.

```bash
AGENT_EGRESS_STAGING_PROBE_RUN_ID=<run-uuid> \
  python manage.py probe_agent_egress --config /run/egress/probes/probe.json
```

For `--temporal`, use a dedicated worker queue with the same run opt-in, configuration and mounted files. Workflow inputs still contain only IDs and a configuration path.

Before sending traffic, verify the deployed registry, network policy, log redaction, TLS material and load-balancer readiness. Start with the default 60-second probe, then run for 360 seconds to cross capability refresh. Check 204 counts alongside proxy admission/completion events and the registry's final revocation record. Clearing or changing the opt-in blocks enrollment and renewal; the owning workflow can still revoke and clean up its existing probe. A controller crash leaves authority bounded by the 30-second lease and the VM by its TTL.

This proves synthetic enrollment against deployed infrastructure. It does not establish general forwarding, upstream credential injection, DNS containment or production readiness. Denial tests, replica loss and certificate rotation still need separate deployment checks.

### Observe a development Tasks run

Set `AGENT_EGRESS_OBSERVATION_CONFIG` on the Tasks worker to a probe JSON file under `AGENT_EGRESS_PROBE_CONFIG_DIR`. Its `team_id` and `run_id` must match the run. Set it before the workflow loads its context; leave `sandbox_id` out of the file.

Observation is off by default. It requires `DEBUG=1`, `MODAL_DOCKER`, a noninteractive cloud run, full network access and an already-selected Modal VM runtime. Resumed VMs are excluded, and selected runs skip repository snapshots.
An invalid observation configuration logs a warning and disables observation for that launch. Fixing the file lets later launches try again.

```text
Tasks creates VM and starts agent using existing routing
  child workflow attaches isolated relay -> enrolls -> sends synthetic probes
  completion or cancellation -> revokes execution -> stops only that relay
Tasks retains ownership of the VM
```

The sidecar reserve takes 1 GiB from the main VM for its whole lifetime, even if observation never starts. A 2 GiB VM leaves the guest 1 GiB. Match guest memory allocations before comparing performance with an unobserved run. [Modal resource configuration](https://modal.com/docs/guide/sandbox-sidecars#resource-configuration).

Each execution has its own relay name and capability file, so delayed writes or cleanup cannot affect a replacement. Bounded observation lasts at most the configured 600 seconds and stops before teardown, VM rotation or workflow continuation. Only run-lifetime enrollment restarts after a handoff. Attached cleanup gets one attempt and a ten-second activity deadline, including queue time. Failure is logged so Tasks can continue; authority expires with its lease if revocation cannot finish.

If the previous execution still owns a live lease, replacement enrollment retries after 30 seconds within its existing three-minute provisioning deadline. It cannot take over a live lease. Configuration errors still stop enrollment immediately.

Cleanup stops the relay and removes its guest capability file when Modal is reachable. The guest deliberately holds a bounded run capability; relay keys and upstream credentials belong outside it. This probe only authorizes `/v1/probe` and does not demonstrate an upstream credential adapter. An actor change invalidates its authorization through the registry.

Observation failures stop that probe and are logged. They do not change the agent's network path. This tests lifecycle integration; it does not enforce agent egress, remove guest credentials or remove agentsh. Named-VM recovery applies to standalone probes, not to ordinary Tasks VM creation. Production certificates, credential adapters and enforced routing remain separate work.

### Enroll selected normal runs

`tasks-agent-egress-enrollment` selects enrollment through the normal Tasks workflow. It is off by default and also requires `AGENT_EGRESS_ENROLLMENT_CONFIG` on the worker. The shared JSON file lives under `AGENT_EGRESS_PROBE_CONFIG_DIR`:

```json
{
  "endpoint_domain": "egress.example.com",
  "region": "test-us",
  "relay_image_id": "im-example",
  "server_ca_file": "/run/egress/server-ca.pem",
  "client_ca_file": "/run/egress/client-ca.pem",
  "client_ca_key_file": "/run/egress/client-ca-key.pem",
  "duration_seconds": 360
}
```

When `route_git_reads` is enabled, the flag also requires a payload naming each selected team, Scout skill and complete repository access set:

```json
{
  "scouts": [
    { "team_id": 123, "skill_name": "repository-review", "repositories": ["example/private", "example/other"] }
  ]
}
```

Every field must match the same entry, including the complete approved access set.
Repository order and case do not affect matching. Separate entries are not combined, and a subset or superset does not match.
The legacy `repository` field still selects exactly one repository; an entry cannot contain both fields.
Selection uses the server-stamped Scout name and requires the `signals.scout_full_network` profile and read-only Git access.
Checkout repositories must belong to the approved set. A run can also use its approved repositories without an initial checkout.
Missing or invalid payloads, other Scouts belonging to the same actor, interactive runs, resume, snapshots and explicitly selected custom images are excluded.
For a selected Git run already eligible for the Modal VM runtime, the worker uses the plain VM base instead of the organization's default custom image.
This does not require an actor-wide VM image override. Nonmatching runs and enrollment without Git routing keep their existing image; explicit run or environment images are not replaced.
The workflow must support Git routing before enrollment starts.
The payload narrows the rollout; existing actor, repository and credential authorization still applies.
Enrollment without Git routing retains its existing selection behavior.

The region must match `AGENT_EGRESS_REGION`. Use separate regional material and a certificate covering `*.egress.example.com`. The worker derives `run-<run UUID without hyphens>.egress.example.com` and binds it to the run's team, actor, execution and provisioned sandbox. No per-run configuration file is needed. Keys stay in worker mounts and the isolated relay; workflow history carries IDs, the configuration path and the enrollment mode.

Set `renew_relay_certificate: true` in the enrollment or probe JSON only after selecting a relay image that supports certificate reload and `client_ca_file`. It defaults to false for existing images and executions. The worker installs the public enrollment CA in the sidecar and renews the same registered key halfway through the certificate's remaining lifetime. The renewal deadline is saved on the run so another worker can continue it.

```text
renew lease -> check registered key -> issue certificate
  publish atomically in sidecar -> SIGHUP identified process
  relay acknowledges reload -> save next renewal deadline
```

The relay retains its private key. The CA signing key stays with the worker. Renewal verifies the process identity before signalling, waits for the reload result and restores the previous file on failure. A failed delivery does not advance the saved deadline. The existing lease and run checks still apply before publication. Renewal cannot restore revoked authority. Enrollment-CA rotation remains separate.

```text
Selected TaskRun -> ordinary VM provision and agent launch
  attach relay -> register execution -> publish bounded capability
  renew lease, capability and certificate until the selected deadline
  parent ends -> revoke and close relay
  maintained enrollment handoff -> revoke old execution, enroll a fresh relay
```

Enrollment uses the existing probe lifecycle. Initial enrollment requires a fresh Modal VM with full network access. Interactive runs also require `maintain_for_run: true`; bounded enrollment and development observation exclude them. Initial enrollment skips snapshots and reserves 1 GiB for the sidecar. By default, agent routing and credentials stay unchanged; the Git opt-in below moves clone/fetch credentials outside the guest. Neither mode changes agentsh or the sandbox network policy.

Deploy the matching proxy image before enabling enrollment. Each proxy replica limits a relay's authenticated TLS key to 32 requests/second with a burst of 512, including requests with missing or invalid capabilities. This covers the configured 256-request probe rounds with room for startup. Changing tokens, connections or identity headers does not create another budget; certificate renewal with the same key and verifier reload preserve it. Budgets are replica-local and reset on process restart, so capacity scales with the replica count. The budget table is bounded by `cache_entries`; new keys are refused when all entries are live.

Excess requests receive 429 before registry lookup or normal audit reservation. Every refusal increments `egress_requests_total{outcome="rate_limited"}`. Audit records include the authenticated relay-key fingerprint; rate-limit records are coalesced to one admission/completion pair per key per ten seconds, subject to audit availability. The metric counts all refusals, while the audit marker identifies affected relay keys without letting rejected traffic fill the shared queue.

Rate-limit responses preserve HTTP/2 connections and bodyless HTTP/1.1 connections, so retrying does not require a new TLS handshake.
An unread HTTP/1.1 body still closes the connection promptly; HTTP/2 closes the rejected stream while other streams can continue.

The feature flag selects new enrollments; turning it off does not revoke running ones. Each activity rereads worker configuration and the run binding. Removing or changing configuration stops renewal; cleanup can revoke and remove its relay even if the configuration file is gone. An unavailable worker leaves authority bounded by the 30-second lease. Delayed cleanup cannot close a replacement relay or the agent VM.

By default, enrollment ends after `duration_seconds` (at most 600 seconds). Set `maintain_for_run: true` in the enrollment JSON, together with `renew_relay_certificate: true`, to keep renewing after that diagnostic window. Standalone probes do not support this mode.

| Mode                     | Diagnostics                            | Enrollment and relay                                                   |
| ------------------------ | -------------------------------------- | ---------------------------------------------------------------------- |
| Default                  | Up to 600 seconds                      | Ends with diagnostics; relay has a three-minute provisioning allowance |
| `maintain_for_run: true` | Same bounded window; failure is logged | Continues until the run stops or its current sandbox expires           |

The parent supplies the sandbox's absolute expiry. The relay process uses its remaining lifetime, and the child workflow gets that lifetime plus one minute for cleanup. Retrying preparation cannot extend the deadline. Missing or expired deadlines refuse enrollment. Provision a client CA that remains valid for the whole window.

In run-lifetime mode, a failed certificate delivery leaves the deadline due for another attempt on the next renewal tick. Capability refresh runs first when both are due. Retries require a valid current certificate and live registration; certificate expiry, a changed key or lost authority ends enrollment. Only acknowledged delivery advances the saved certificate expiry and refresh deadline. A renewal activity that exhausts its timeout still ends enrollment.

Both modes stop before sandbox replacement or workflow continuation. Run-lifetime enrollment then creates a fresh execution, relay key and capability on the selected sandbox. Continuation rechecks the current flag, configuration and sandbox binding, and keeps the sandbox's original expiry. A successful rotation uses the replacement's expiry; an abandoned rotation re-enrolls the original only if its routing was restored. Bounded observation does not restart.

Maintained rotation explicitly permits a directory resume snapshot at the approved workspace mount and reserves relay memory on the new VM. Ordinary observation still rejects snapshots; full-filesystem snapshots and other mount paths are not accepted for this handoff.

This is stop-and-re-enroll, with a fail-closed gap rather than uninterrupted traffic. Old authority is revoked or expires with its lease; a failed handoff cannot restore it. Delayed cleanup targets only its own execution and relay. Enrollment failure is logged and does not fail the agent run; this still authorizes only synthetic probes. Validate continuation and snapshot rotation on the deployed worker before expanding the cohort.

Automatic snapshot rotation serves idle interactive runs with resume snapshots enabled. Selected interactive runs can enroll when run-lifetime maintenance is configured. A live rotation canary still needs that profile and a sandbox deadline reached during the test; enabling enrollment alone does not trigger rotation.

## Run the processes

### Container images

From the repository root:

```bash
docker build -t agent-egress-proxy -f products/tasks/services/egress-proxy/Dockerfile products/tasks/services/egress-proxy
docker build -t agent-egress-relay -f products/tasks/services/egress-proxy/Dockerfile.relay products/tasks/services/egress-proxy
docker run --rm --read-only --cap-drop ALL --security-opt no-new-privileges \
  -p 127.0.0.1:8443:8443 \
  --mount type=bind,src=/run/egress,dst=/run/egress,readonly \
  agent-egress-proxy -config /run/egress/proxy.json
```

The proxy runs as UID/GID 65532 with no shell. Give that user read access to its mounted configuration and keys. Its admin listener stays on loopback inside the container; do not publish it.
The relay image includes Python and OpenSSL for enrollment; the controller locks with Python's `fcntl.flock`. The image defaults to `sleep infinity` for manual runs. Modal's controller supplies its own sleep command, then starts `/usr/local/bin/egress-relay` after installing its configuration and certificate.
It runs as root inside the isolated sidecar because the controller writes `/run/egress` and may pin the development endpoint in `/etc/hosts`. Moving those writes to a user-owned directory and removing the hosts-file override must precede running the relay as UID/GID 65532.

Local Docker builds target the host architecture and are for smoke tests. Use the Modal builder above for the sandbox image.

Both builds cross-compile Go for the target architecture, use digest-pinned bases and copy only Go source and module files. Pass `--build-arg COMMIT_HASH=<revision>` when building a release; local builds default to `development`. No credentials or configuration are baked in.
CI starts both images with temporary TLS material, checks readiness and verifies that a request through the relay reaches the proxy and is rejected without a capability. Run the same check locally with `bash products/tasks/services/egress-proxy/scripts/smoke_images.sh` after building the images above.
After tests and image smoke checks pass, the `Agent Egress` workflow publishes multi-architecture images from GitHub-hosted Ubuntu runners on master in the repository with `CD_DEPLOY_ENABLED=true`:

- `posthog-agent-egress`: the regional service.
- `posthog-agent-egress-relay`: the Modal sidecar.

Each shared-services ECR image has an immutable full-commit tag and an ordered `r<position>-<short-sha>` alias for Kargo. The workflow verifies that the alias resolves to the published digest and prints the digest in its summary. Push and manual runs for the same commit serialize, and retries reuse an existing commit image. `ORDERED_IMAGE_ALIAS_PAUSED=true` pauses publication of both tags. Pull requests only build and test; manual publication also requires master.

The ECR repositories and their publisher permissions must exist before enabling publication. Consume images by digest; a release does not update the development probe's `relay_image_id` or deploy the service. Certificate delivery and regional deployment remain separate work.

### Local binaries

From the repository root:

```bash
go -C products/tasks/services/egress-proxy build -o /tmp/agent-egress/ ./cmd/...
/tmp/agent-egress/egress-proxy -config /run/egress/proxy.json
/tmp/agent-egress/egress-relay -config /run/egress/relay.json
```

Run each command in its own process.
The proxy configuration names its TLS material, verification bundle and regional registry:

```json
{
  "certificate_file": "/run/egress/server.pem",
  "private_key_file": "/run/egress/server-key.pem",
  "client_ca_file": "/run/egress/relay-ca.pem",
  "verification_keys_file": "/run/egress/verification-keys.json",
  "registry_url": "https://registry.example.com",
  "registry_region": "test-region",
  "registry_signing_key_file": "/run/egress/registry-key"
}
```

The relay configuration names the exact run authority and its own client certificate:

```json
{
  "endpoint": "https://run-a.egress.example.com",
  "admin_address": "127.0.0.1:9091",
  "certificate_file": "/run/egress/relay.pem",
  "private_key_file": "/run/egress/relay-key.pem",
  "client_ca_file": "/run/egress/enrollment-ca.pem"
}
```

Use `registry_ca_file` or `server_ca_file` for a private registry or regional CA, respectively.
Keep relay private-key files outside the guest's filesystem.
The relay receives the capability from the guest's `Authorization` header.
Neither process accepts CONNECT or general upstream destinations.

| Setting                    | Proxy default    | Relay default    |
| -------------------------- | ---------------- | ---------------- |
| `listen_address`           | `:8443`          | `127.0.0.1:8080` |
| `admin_address`            | `127.0.0.1:9090` | `127.0.0.1:9090` |
| `metrics_address`          | disabled         | disabled         |
| `request_timeout_seconds`  | 30               | 330              |
| `shutdown_timeout_seconds` | 10               | 10               |

The relay's request budget includes connecting to the proxy and forwarding its response.
The proxy's budget covers lookup, request handling and any upstream transfer.
The relay also waits at most 30 seconds for response headers.
The worker provisions a 330-second relay budget for the default 300-second Git transfer budget.
If increasing the Git timeout, update the provisioned relay budget too, retaining room for connection and forwarding time.
Deploy the worker change before using long transfers; existing relays retain their launch configuration.

Listener addresses must use IP literals. Administration must bind to loopback.
It exposes `GET /livez`, `/readyz` and `/metrics` on its own listener; those routes do not exist on the request listener.
Set `metrics_address` (for example, `:9092`) for a separate metrics listener that serves only `GET /metrics`.
Restrict that port to the metrics scraper through network policy. Keep it off public Services and load balancers.
The listener has no authentication; use loopback unless the deployment enforces that restriction.
Each metrics endpoint allows one collection at a time and five scrapes per second, with a burst of five. Excess scrapes return 503 before collection.
The listeners have separate budgets, so a busy network scraper cannot exhaust the loopback admin endpoint's capacity.
Administration stays on loopback.
Use `egress-proxy -config /run/egress/proxy.json -healthcheck ready` for a Kubernetes exec readiness probe, or `-healthcheck live` for liveness. The relay supports the same flags with its own configuration.
The check calls the configured loopback listener directly, refuses redirects and exits nonzero on failure within two seconds. It needs no shell, upstream credentials or access to the TLS key files.
Readiness checks local material and audit health, not registry or upstream availability.
Keep a relay's plaintext HTTP listener on a provider-isolated bridge if it must be reachable outside loopback.

Proxy limits default to `lookup_timeout_seconds=2`, `cache_entries=10000`, `cache_lookups=64` and `audit_capacity=4096`.
The limits are configurable; unknown configuration fields and invalid limits stop startup.

Send SIGHUP to the proxy after replacing its referenced TLS, CA, verification-key or registry-key files.
It loads them together and retains the active configuration if any file is invalid.
Failed reloads log the reason to stderr without exposing file contents.
Every request checks the current client CA, including requests on reused TLS connections.
The relay also reloads its certificate, key and server CA files on SIGHUP. Renewed certificates must use the same public key; a new key needs a new execution registration.
Set `client_ca_file` to the enrollment CA bundle trusted by the regional proxy. Reload verifies the candidate's client-authentication chain against this bundle. Existing configurations can start without it, but cannot reload certificates until it is configured and the relay restarted.
Successful relay reloads replace the upstream connection pool and close its idle connections. In-flight requests can finish, and new requests use the renewed certificate even on an existing guest connection.
Invalid material leaves the previous material active. Readiness and new requests fail once that certificate expires. Opted-in workers issue and publish renewed certificates through the existing renewal activity; SIGHUP does not extend enrollment or relay process lifetime.
Listener addresses, endpoints and limits require a restart.
SIGINT and SIGTERM drain requests, then audit output, each within the shutdown timeout.

### Audit output

The proxy writes versioned admission and completion events as JSON lines to stdout; lifecycle logs go to stderr.
Events include a generated request ID, trusted run identity when authorization succeeds, operation, outcome, status and duration.
They exclude tokens, raw URLs, headers and bodies.
Prometheus counters distinguish unavailable authorization, rejected identity, relay transport failures and reload failures.
The proxy exports `egress_certificate_expiration_timestamp_seconds{role}` for the loaded serving leaf and each configured CA bundle.
The bounded roles are `server`, `server_ca`, `client_ca`, `registry_ca`, `git_grant_ca` and `git_upstream_ca`.
Set the proxy's optional `server_ca_file` to the public issuer bundle to monitor its expiry; this does not change client authentication or upstream trust.
Each bundle reports its earliest certificate expiry, including expired certificates retained during rotation. System trust stores are not reported.
File changes become visible only after a successful reload or restart. A failed reload keeps the previous expiry values.
Use cert-manager metrics to monitor upstream serving leaves, which the proxy does not load from files.

Each request passing the rate limiter reserves room for both events before authorization.

| Failure                                 | Behavior                                                                                                                                  |
| --------------------------------------- | ----------------------------------------------------------------------------------------------------------------------------------------- |
| Output stalls and the queue fills       | New admissions receive 503 and increment `egress_audit_rejected_total`. Health checks stay healthy; admission resumes when output drains. |
| Output returns an error                 | New admissions receive 503, readiness and liveness fail, and `egress_audit_export_failed` becomes 1 until restart.                        |
| Collector or log storage is unavailable | Successful stdout writes do not acknowledge central delivery. Recovery and loss depend on collector buffering and node-log retention.     |

Configure the supervisor to restart on liveness failure and send SIGTERM for normal shutdown.
Queue pressure and planned draining do not fail liveness.
Shutdown attempts to drain accepted events; an output error, crash or drain timeout can lose buffered events.
This is bounded asynchronous output, not a durable audit guarantee. Deployment must connect stdout to the regional log collector.

## Adapter contract

Each run has a registered hostname, such as `run-a.egress.example.com`; many can share one regional load balancer.
On every request, the verifier checks TLS SNI, HTTP Host, signed run identity, actor, execution and relay certificate key against the registration.

The guest supplies its capability in `Authorization`.
The relay forwards it and uses mTLS to prove it holds the registered private key.
After verification, a future adapter must strip the capability and caller-supplied upstream auth before injecting managed credentials into a new upstream request.
The relay only connects to its configured endpoint. It rejects CONNECT, absolute request targets and protocol upgrades.

The relay does not retry writes after an upstream failure, even with an idempotency header.
This can return 502 when a stale connection fails before sending any bytes.
Safe retries need an operation that tolerates repetition, or transport support that proves the request was never sent.

`relay.Config.OnError` reports a failure category, never raw errors, URLs or credentials.
The callback must be safe for concurrent calls and must not block. Client errors stay generic.

`relay.Config.RequestTimeout` must be positive. It covers connection setup, upload and the full response; an earlier caller deadline wins.
Choose a budget that allows long streams to finish. Expiry cuts off an active stream.
The relay sets the same deadline on reads from and writes to the guest. Response wrappers must support `SetReadDeadline` and `SetWriteDeadline`, or expose the underlying writer through `Unwrap`.
If either deadline cannot be set, the relay reports the failure through `OnError` and aborts before sending anything upstream.

### Git read adapter

The request listener mounts `internal/gitread` only when `git_read` is configured.
Without it, Git paths return 404. Sandbox launch and credential removal require a separate rollout.

```text
Relay -> mTLS + run verification -> audit reservation -> Git read grant
      -> Smokescreen CONNECT -> verified GitHub HTTPS with injected token
```

The caller verifies the capability and relay identity first, reserves audit capacity,
then calls `Prepare` with that registration. `Lookup` reads an already-published grant;
it must not mint or refresh credentials. A grant binds the repository and credential
version to the exact team, run, execution, actor, epoch, relay key and authority.
Missing, revoked or expired grants deny access. Lookup failures return unavailable.
Token minting and coordinated refresh remain with the existing Tasks worker owners.

The supported paths follow [Git's smart HTTP protocol](https://git-scm.com/docs/http-protocol):

| Request                                                            | Operation                                 |
| ------------------------------------------------------------------ | ----------------------------------------- |
| `GET /v1/git/{owner}/{repo}.git/info/refs?service=git-upload-pack` | Discover refs                             |
| `POST /v1/git/{owner}/{repo}.git/git-upload-pack`                  | Clone/fetch negotiation and pack transfer |

The adapter creates a new header set, injects Basic authentication for `x-access-token`,
and sends only to `https://github.com/{owner}/{repo}.git/...`. Guest authorization,
cookies and other headers are dropped. Git protocol v2 is allowed; other protocol
header values are rejected. Redirects, pushes, LFS and other paths are refused.
Response headers are limited to the Git content type and `Cache-Control: no-store`;
upstream errors have generic responses. Successful pack data streams to the guest.

The listener applies the existing per-relay rate limit and reserves both audit records before lookup or forwarding.
Git records include the credential version and transferred byte counts, without repository paths or tokens.
Admission records authorization; completion records the transfer outcome. A partial response is marked `interrupted` and aborted. If renewal caused the failure, completion also includes `failure_reason` as `authorization_denied` or `authorization_unavailable`. Failure before response headers uses the corresponding denial or unavailable outcome instead of blaming the upstream.
An authorization failure can reset the stream before the proxy sends its HTTP error. In that case the relay returns 502; the audit event retains the authorization failure.

Add this block to the proxy configuration to enable Git reads:

```json
{
  "git_read": {
    "grant_url": "https://registry.example.com",
    "grant_signing_key_file": "/run/egress/git-grant-key",
    "smokescreen_url": "http://smokescreen.smokescreen.svc.cluster.local:4750"
  }
}
```

The grant endpoint requires HTTPS and its dedicated credential-lookup key, not the registry key.
Terminate TLS in a local listener that forwards to Django over loopback.
Django requires a `127.0.0.1` or `::1` transport peer as well as the HTTPS marker; forwarded client-address headers cannot satisfy this check.
The local listener must restrict the grant route and methods, strip caller headers, set the HTTPS marker, and forward the scoped service authorization.
`grant_ca_file` and `upstream_ca_file` optionally replace system trust for their respective connections.
Both default to system certificate validation. Smokescreen is required; denied or failed CONNECT requests never fall back to direct access.
The grant client connects directly to its configured regional endpoint, refuses redirects and fetches a current grant for each Git request.
Reload builds new clients and swaps them only after all material validates; a failed reload retains the previous configuration.

Upload-pack requests accept plain or gzip bodies, with a 4 MiB limit on both wire
and decoded sizes. Partial-clone checkouts can request tens of thousands of blobs
at once. The adapter buffers this bounded negotiation before forwarding
it uncompressed. The client must finish sending the body within the initial
authorization lease, capped by the earlier of the request's hard deadline and the
caller's deadline. Renewal starts after the body is complete. Pack responses stream
without whole-response buffering.
During a transfer, the proxy schedules the next run-identity and repository-grant
check within ten seconds, or halfway through the remaining lease if sooner.
It starts earlier when needed to leave time for both lookup budgets.
Once the hard deadline is the limiting bound, checks stay at the ten-second
cadence until that deadline ends the request; they cannot extend it.
Only a newly fetched lease can extend the transfer. During a registry outage,
the existing cache can keep using an unexpired lease; it cannot extend it.
The repository-grant check is uncached. A failed grant check, an authorization
denial or the loss of a usable registry lease aborts the stream. An expired lease
cannot be revived.

`git_read.request_timeout_seconds` defaults to 300 and accepts up to 3600 seconds.
It is separate from the general request timeout. The original capability,
certificate chain, injected credential and caller deadline remain hard limits,
even when later checks return longer-lived credentials. Each check uses the
current verifier key and client CA bundle. Credential rotation affects the next
request; it does not replace authentication on an existing upstream connection.
The grant endpoint allows a burst of 60 lookups and refills at two per second,
shared by all repositories in an execution. This covers ten parallel transfers
renewing every five seconds, with the burst available for setup and shorter
renewal intervals. It remains a lookup-rate limit, not a transfer-capacity guarantee.
Each replica admits at most four Git requests per execution, eight per team and
16 in total. Admission uses verified identity, before credential lookup or body
buffering, and refuses excess requests with `429`, `Retry-After: 1` and the audit
and metric outcome `concurrency_limited`. There is no waiting queue. Completion,
cancellation and errors release the slot; key reloads preserve active counts.
The worker starts a run's initial clones in waves of at most four to stay inside the
per-execution limit, and a clone refused with `429` retries on the longer capacity
budget instead of the ordinary clone delays.
These initial limits bound retained negotiation bodies to 64 MiB of payload per
replica, excluding allocation overhead and stream buffers. Slow-reader capacity
and backpressure still need measurement before raising them. The caps bound
retention; they do not guarantee fair scheduling when several teams fill a replica.
Deploy this endpoint budget before enabling long transfers.
The response writer must support read/write deadlines. A failed response stream is
aborted rather than reported as a complete pack.

Tests run actual `git clone`, `fetch` and denied operations against a local
[`git-http-backend`](https://git-scm.com/docs/git-http-backend), using synthetic tokens.
They exercise token replacement, scope checks, stripped headers and cancellation.
Slow-stream tests cover lease renewal, withdrawal, expiry and signing-key retirement.
Listener tests also cover TLS grant lookup, CONNECT routing, copied-capability denial, audit failure and partial responses.
They do not prove cloud transport or sandbox credential removal.

### Git grant publication

`AgentEgressGitGrants.publish` stores one repository's read credential on an active execution.
The existing Django encrypted field protects the payload at rest in the regional database.
The trusted worker must authorize the repository, resolve the correct actor's token, and supply a validity deadline no later than the upstream token's expiry.
Publication accepts at most one hour of validity; it does not infer expiry from token prefixes or change the minting identity.
Set `publish_git_read_grant: true` in the regional enrollment config to publish grants
for read-only runs. It is off by default.
The worker reads the protected `github_access_repositories` set independently of checkouts, falling back to `repositories` or the task repository only when the access field is absent.
An explicit empty or malformed access set denies publication; it cannot fall back to checkout access.
The set can contain up to ten repositories from the team's GitHub installation.
The worker mints a separate contents-and-metadata read token for each repository, validates the complete set, rechecks the permissions and installation, then publishes one version atomically.
It keeps GitHub's actual expiry and does not reuse the legacy
token cache, which does not store expiry.

Enrollment publishes the first grant. The existing GitHub credential refresh activity
rotates it, reading the live execution from run state. Publication checks authority
again after minting; a delayed refresh cannot overwrite a newer grant or a withdrawal.
If any mint fails transiently, no partial set is published. The previous set keeps its original expiries only if every repository in it is still authorized; otherwise it is cleared.
A rejected repository scope or changed permission set clears the previous grant.
The execution keeps the opt-in separately, so refresh can retry first publication
after a temporary owner lookup failure. A withdrawn grant stays withdrawn.
A failed refresh emits `agent_egress_git_refresh_failed` without token values. Ineligible runs receive no
grant. Losing the repository or integration clears the existing grant at refresh.

This opt-in only exercises worker publication. Sandbox tokens and Git routing stay
on their existing path; initial enrollment still follows cloning and agent launch.
Initial publication runs in its own activity while the workflow renews the execution lease.
The activity has three minutes for serial minting and route setup across the set. The parent waits up to six minutes for enrollment and publication before failing the required Git path.
Heartbeats detect a lost worker within ten seconds, leaving room to retry within the publication budget.
Slow minting does not suspend renewal; cancellation or loss of authority stops publication and closes the execution.
If optional publication exhausts its retries, enrollment continues without a Git grant and the existing refresh activity can retry later.
Public sandbox repositories need no token; GitHub's rejection of a repository scope leaves it without a grant.
Set `route_git_reads: true` alongside `publish_git_read_grant`, `maintain_for_run`
and `renew_relay_certificate` to use the adapter for the initial Git cohort. Deploy
the proxy's `git_read` configuration, HTTPS grant endpoint and lookup key first.
Only fresh, noninteractive, read-only runs with an explicitly selected GitHub repository access set and
the default image qualify; public sandbox repositories are excluded. Repository snapshots, baked clones, sandbox rotation
and workflow continuation are disabled for this pilot.

```text
Create VM -> enroll relay -> publish repository grant -> install Git route -> clone
Git -> credential helper reads current run capability -> private relay HTTP listener
    -> mTLS regional proxy -> GitHub with worker-minted repository token
```

The parent waits for the grant and route before cloning. Enrollment failure stops
the clone; there is no raw-token fallback. The protected `agent_egress_git_reads`
run state keeps later refreshes from writing `GITHUB_TOKEN`, `GH_TOKEN` or a
token-bearing remote. A resumed run carrying this flag is refused until resume
support is implemented. Refresh still rotates the encrypted grant.

The workflow negotiates Git routing through a versioned input before the worker
removes guest tokens. Older histories keep their previous command sequence.
Git configuration is installed in both the control and task filesystem views.
Grant refresh also runs without a task-linked integration, and sibling token
rotation cannot deliver a user token to a scoped run. If required relay maintenance
ends unexpectedly, the parent fails the run; optional observation remains non-fatal.

Git's credential helper reads the capability file on each authentication challenge.
It returns it as the Basic password for that relay and an explicitly granted repository path only; it does not
store it in Git config or remotes. The proxy accepts this form only on enabled Git
routes and still requires the bound relay certificate. The guest-to-relay hop uses
the provider's private HTTP bridge; relay-to-proxy traffic uses mTLS.

This cohort supports clone/fetch, not pushes, `gh`, LFS or submodule credentials.
Other credentials and direct sandbox networking retain their current behavior.
Transfers remain bounded by the relay timeout and the grant's authorization lease;
long transfers need a separate continued-authorization design before rollout.

```text
Worker: publish_repositories(version, previous_version, repository credentials)
  -> active execution + matching previous version
  -> encrypted grant
Proxy: scoped HTTPS lookup
  -> recheck execution and repository
  -> credential + version + current lease
```

Retries with the same version and payload are idempotent.
A delayed rotation cannot overwrite a newer version.
`clear` removes the credential and advances its version, fencing earlier publishers.
Execution revocation, replacement and sandbox cleanup erase the payload.
Expiry denies access even when cleanup has not run; an abandoned row can retain expired ciphertext until cleanup.
Registration metadata lookups do not load or return the credential.

`publish_repositories` replaces a complete set of up to ten repository credentials under one version.
Each repository has its own token and expiry; lookup returns only the exact repository named in the service JWT.
Duplicate repositories, empty sets and invalid lifetimes are refused before the stored set changes.
Reordering an identical retry is safe. Omitting a repository removes its grant; a stale publisher cannot add it back.
The proxy can retain previously fetched authority until its existing lease expires.
Single-repository publication keeps the existing stored format and lookup response.
Deploy compatible readers and refresh workers before enrolling multiple repositories; older readers refuse the set and older workers can clear it.
The worker and Git route setup support sets, and the cohort payload must select the complete set before enrollment.
Existing single-repository entries do not select larger sets. GitHub API access remains separate work.

The grant endpoint has its own `posthog:agent_egress_credentials` audience and `AGENT_EGRESS_CREDENTIALS_JWT_SECRETS` key list, newest first.
Provision separate values per region; there is no default or fallback to the registration key.
Tokens last at most 30 seconds and bind team, run, execution, region, repository and the `git_read_grant` operation.
The endpoint requires HTTPS and returns `Cache-Control: no-store` on every response.
After authentication and claim validation, an atomic Redis budget limits each team's execution to a burst of 60 lookups, refilling at 7,200 per hour.
Rotating the lookup JWT does not reset the budget. Exhaustion returns `429` with `Retry-After`; an unavailable budget store returns `503` without reading the grant.
The Go client refuses HTTP and redirects, checks the returned binding, and distinguishes denial from unavailability.
Neither endpoint nor client mints an upstream token.

This slice supplies storage, opted-in worker publication and a proxy client.
It does not mount the adapter, provision the service key, or remove sandbox credentials.
The credential client requires a verified TLS path to Django; the metadata client's optional cluster HTTP path does not apply.
Before serving Git traffic, maintain proxy state within its lease without a database lookup for every Git request.

### GitHub API read grants

`AgentEgressGitHubGrants` stores API read credentials separately from Git transport credentials.
Each credential pins one exact repository name and numeric ID, a project integration reference, an installation ID, an expiry and a subset of `pull_request_search`, `pull_request_list`, `pull_request_get`, `pull_request_files` and `pull_request_reviews`.
Trusted launch code sets `TaskRun.github_api_read_access` before provisioning, separately from checkout repositories:

```json
{
  "repositories": [
    { "repository": "example/repo", "repository_id": 123, "operations": ["pull_request_get", "pull_request_files"] }
  ]
}
```

The contract permits up to ten unique repository names and IDs and rejects unknown operations or fields.
Missing IDs grant nothing; old name-only scopes and stored credentials are not upgraded automatically.
The run must also have `github_read_access: true` and brokered Git delivery enabled. Missing or invalid API access grants nothing, even when Git reads are enabled.
The task API cannot write this model field. Old values in run-state JSON are ignored, and existing runs receive no scope during migration. Prompt text and cohort selectors do not supply it.
Any declared API scope suppresses legacy GitHub token delivery, including refresh, follow-up messages and sibling-token propagation. Keep the field present when withdrawing access; use an empty repository list. Resume remains unsupported. Run creation and startup check resume ancestry and shared Pi sessions, including previously rejected successors. A recursive query reads only reachable lineage metadata from the writer, expanding each shared session once. Only missing or null parents are roots; other parent values must be UUID strings. Checks refuse histories above 4,096 reachable runs, including the prospective successor. A refused Pi session attachment rolls back the successor; prewarming returns its normal empty result. Ownership and branch validation run before history admission. A project can have one transaction checking history at a time; other tasks in that project share this budget. Contention or a query exceeding one second returns a retryable 503. The lock lasts until the enclosing database transaction ends; the query timeout is not a transaction deadline. Parent references are capped at 128 serialized characters. Unrelated task history does not count toward that limit. Scheduled attachments gain longer retention only after the history check passes; dispatch waits until retention is ready. Pending preparation appears in overdue metrics. Once due, a preparation still pending five minutes after run creation fails in the existing dispatcher sweep; late finalization cannot reopen it. The user can retry with a new run.
Rollout must start with a fresh sandbox. API-scoped runs skip repository snapshots even without Git enrollment. Refresh and follow-up handling clear managed GitHub credentials in both the task and control filesystems and preserve credential-free relay routes. Cleanup failure blocks follow-up delivery but does not prevent external grant renewal. Scoped cleanup caps stdout at 1 KiB and discards stderr in the worker. This cannot erase credentials a previously running guest copied elsewhere or inherited in a process environment.
Bounded task-filesystem commands carry the namespace-entry helper inline, so there is no separate setup command that can emit uncapped output. The same execution timeout covers entry and cleanup.
Declarations and tokens pin repository IDs. PR get/list responses must match the granted base repository ID and name; forked head repositories are allowed.
Search, files and reviews are refused before dispatch because their responses do not identify the repository.
Requests use GitHub's [named PR endpoints](https://docs.github.com/en/rest/pulls/pulls) with the ID-scoped token. A result for a different ID is refused even when the name matches.
Publication and lookup check the current access contract; withdrawing a repository or operation denies its existing credential before the next refresh.

`AgentEgressGitHubPublisher` mints one installation token per approved repository with `pull_requests:read` and `metadata:read`, using GitHub's documented [`repository_ids` parameter](https://docs.github.com/en/rest/apps/apps#create-an-installation-access-token-for-an-app).
It uses the team's GitHub integration, verifies the repository owner, returned ID/name pair and exact requested permissions, then rechecks access and the exact integration after minting.
Before the first mint, the worker stores the initial repository IDs, names and operation ceiling alongside the integration reference and installation ID under the run lock.
That binding survives mint failures and empty credential sets. Refresh requires an existing binding and cannot create one from a changed declaration.
The first successful locked binding starts that ceiling. If access changes before it is stored, the attempt fails without minting; a later explicit initialization can use the current trusted declaration.
Refresh can restore a withdrawn subset while the binding exists. An empty declaration fully withdraws the grant; a cleared grant requires a new execution.
A changed ID or name, a new repository, broader operations or a replacement connection also requires a new execution.
If the declaration narrows during minting, discard that batch and keep the original binding. Initial publication retries before marking API grant readiness; periodic refresh retries on its next tick.
Repositories that clone without credentials still need an explicit API grant and installation access.
The existing Git enrollment and credential refresh activities call it.
When a run declares API access, a refused initial publication fails enrollment. Task startup requires usable API credentials for every requested repository and operation, separately from Git route setup. A nonempty declaration with no effective authority remains denied; an explicitly empty declaration needs no grant.
Current API eligibility still requires the explicitly selected brokered Git mode. A publication marker alone does not establish readiness. Older executions without that marker can proceed if their current grants pass the same checks.
The enrollment activity retries initialization; ordinary refresh cannot create a missing binding. Repeating successful initialization is safe.
Tokens go into the encrypted API grant, never sandbox files or environment variables. Git tokens keep their existing permissions.
A transient mint failure preserves an authorized grant until expiry; cleanup reloads the current binding under the run lock and clears withdrawn access, including an empty binding left by a failed first mint. Known unavailable repositories and confirmed renames of the granted ID are omitted independently and retried on refresh, including when the published set is empty. Malformed or broader identity responses fail the batch. An explicit clear stores a tombstone that refresh cannot revive.
Retryable initial API publication failures are redacted and retried by the enrollment activity. Exhausted retries leave API grant readiness unavailable; periodic refresh remains best-effort and logs no token values.
No product configuration enables API access in this change.

Publication replaces the complete encrypted set, up to ten repositories, under a separate version.
It requires a live execution and the expected previous version; identical retries are safe.
Lookup rechecks run authority, including cancellation and terminal status in the grant read, and requires the exact repository and operation.
Publication and lookup require the original project's GitHub connection to exist, still name the same installation and not be marked unavailable.
The grant query includes the current task provider and GitHub access policy.
Another project's shared installation or a new connection to the same installation cannot keep an old grant valid.
Withdrawal advances the version even before the first publication, so an in-flight publisher cannot restore withdrawn access.
Revocation, execution replacement and sandbox cleanup clear both grant payloads.
Credential expiry stays independent of lease renewal.
Local withdrawal does not revoke a token at GitHub; a token leaked from a trusted worker or store can remain valid until its upstream expiry.
Publication refuses to mint with an empty encryption-key list or the public fallback as the primary write key.
API token mints use a separate shared allowance keyed by GitHub App client ID. Its initial operator ceilings are 30/minute and 300/hour, with the default BATCH reserve, configurable through `GITHUB_AGENT_MINT_PER_MINUTE` and `GITHUB_AGENT_MINT_PER_HOUR`. Rate-limit responses publish a shared cooldown using Retry-After (60 seconds when absent). Budget exhaustion defers publication and preserves still-authorized credentials until expiry; it does not affect legacy token minting. These are conservative rollout ceilings, not measured capacity.
Publication reserves the whole repository batch before minting and checks the shared cooldown before each request. A denied batch sends no mint requests.

The private executor accepts `POST /api/projects/<team>/internal/agent_egress/runs/<run>/executions/<execution>/github_read/`.
It is absent from the shared API router. Run `products.tasks.backend.agent_egress_github_asgi:application` in a dedicated ASGI process, bound to loopback behind the private TLS forwarder. The listener accepts only the canonical path and local clients; environment aliases and other paths are refused before Django receives a body.
The listener admits at most four requests per process without queueing and limits uploads to three seconds and 4 KiB, including chunked uploads without Content-Length. Slots cover the complete Django response and are released on error or disconnect. Extra requests return 503. Keep this process separate from the public web pool.
After authentication, each team can have one GitHub read in flight per process. Additional reads return 429 with a one-second retry delay. This does not reserve pre-authentication or response-delivery capacity for other teams; the trusted forwarder must enforce per-team admission through response completion before rollout.
It requires HTTPS from the local TLS forwarder and a separate `posthog:agent_egress_github` service JWT.
Configure `AGENT_EGRESS_GITHUB_JWT_SECRETS` independently, newest first; an empty key list disables authentication.
The JWT binds `team_id`, `sub` (run), `execution_id`, `region`, `repository`, `operation` and `body_sha256` (SHA-256 of the exact JSON request bytes). Include integer `iat` and `exp`, at most 30 seconds apart.
Registry and Git credential-read tokens cannot authorize execution. A token can repeat only its signed request during that window, subject to the live grant and installation budget.

The executor currently supports `pull_request_get` and `pull_request_list`. Get requires `pull_number`; list accepts `state`, `page` (1–100) and `per_page` (1–100, default 30).
The other declared operations return `github_operation_unavailable` before contacting GitHub. Unknown fields, raw queries, caller-supplied URLs and redirects are refused.
Responses return `repository`, `operation`, `credential_version`, `items`, `next_page` and `incomplete`. Items contain only approved PR, user and repository metadata fields; temporary clone credentials and unknown fields are omitted. Each page is a new authorized request; upstream Link URLs are never followed. Lists stop at page 100 and mark a full final page incomplete.

Before reading grants, the executor charges a shared per-team/execution bucket: burst 60, refilling at two requests per second, unchanged by service-token rotation. Exhaustion returns 429; an unavailable bucket store returns 503.
The executor charges a separate shared agent allowance per installation/resource before using the installation's existing `BATCH` budget through `async_github_request`, with source `agent_egress_github`. The allowance is one tenth of each shared window, rounded down with a minimum of one, with the default priority reserve. Unknown core tiers use 5,000/hour. New teams, runs and token versions do not reset it. Successful core responses update the shared observed installation tier.
It inherits that limiter's reduced per-process fallback during Redis outages. Budget or upstream throttling returns 429 with `Retry-After`, without retrying inline.
Requests are capped at 4 KiB and upstream responses at 2 MiB. The executor requests uncompressed bodies, disables decompression for both proxy CONNECT replies and upstream responses, and rejects unexpected encodings. Connect and idle-read timeouts are three seconds. One ten-second timer covers both admission gates, agent retry-delay lookup, connection, header handling and streamed body reads. Expiry closes the HTTP connection and releases the request slot, even if an admission callback is still running. Installation-budget refusal returns a fixed 60-second retry delay without another cache lookup.
Admission uses four worker threads; optional quota-header persistence uses a separate two-thread pool. A canceled request keeps its callback permit until the callback finishes. Excess admission calls fail closed without queuing, and a late admission result cannot dispatch HTTP. Quota writes do not delay the response. Each installation has one active write and one replaceable pending observation, across at most two installations per process. Excess writes are skipped while retaining the local quota observation. Successful quota headers update the observed installation tier before the body is read. The shared cache does not provide global observation ordering. Shared quota-cache writes use 200 ms socket and connection timeouts and remain best effort; these limits do not bound DNS resolution or the separate database authorization work.
The Redis limits override URL options and quota writes do not retry. A cold quota-cache connection can retain a callback permit during DNS resolution. Explicit `REQUESTS_CA_BUNDLE` or fallback `CURL_CA_BUNDLE` settings must point to a PEM file; the default is Requests' packaged CA bundle. Hashed directories are refused to avoid lazy reads during the TLS handshake. Loading the file stays outside the async HTTP work.
HTTP requests share pending DNS lookups within each event loop. A dedicated four-worker pool bounds DNS work across all loops in the process; excess destinations fail closed. A canceled caller leaves the lookup counted until it finishes, but cannot dispatch an HTTP request afterward. This also preserves the HTTP deadline for synchronous calls using a temporary event loop, whose shutdown does not wait for the DNS workers.
The executor validates repository identity in returned PR objects and applies the actor's integration access, account-block and verified-domain policies before dispatch and after acquiring the release locks.
Account-block checks use the security facade's strict decision API. Missing, incomplete or unsupported snapshots, evaluation errors, and unavailable enforcement settings for matching blocks return 503 without dispatching or releasing results.
The writer publishes the version, body and checksum together. Cold readers verify the body; warm readers poll metadata and reuse verified rules. Missing or damaged checksums cannot authorize strict callers, while legacy callers retain readable rules during mixed-version rollout.
Strict reads use one-second Redis socket/connect budgets; legacy reads keep their default budget and can retry after a strict-only failure. These budgets do not bound waiting for a shared refresh. Sync telemetry runs outside the refresh lock even when strict reads are refused; telemetry failures do not change authorization. Unavailable decisions retain actor and matched-rule attribution.
The GitHub executor checks the identity-only `account` security surface. It does not claim to evaluate a sandbox's source IP. Strict rules need a matching hub confirmation less than 30 minutes old; a cached disabled enforcement flag cannot allow a matching block. Existing login and gateway callers retain their availability and shadow-mode behavior. Every strict decision rechecks Redis metadata before allowing dispatch or releasing a result. Unchanged metadata reuses the parsed index; a failed check refuses the request. Legacy callers retain the 30-second memo window.
Only a direct 200 or 304 response from the configured hub can confirm a snapshot; redirects are refused.
Grant reads load the credential with the run and task authority snapshot. The dedicated GitHub listener omits authorization session middleware, so each explicit actor check loads current rules before and after the upstream call. Private-channel membership is rechecked too. Inactive organizations and organizations pending deletion cannot publish or resolve API grants.
API credentials are revalidated on publication and cannot be passed as Git transport credentials. Cleanup retries erase payloads left by older workers without replacing the original revocation audit fields.
After preparing the result and checking the connection, a short transaction locks the task, then the run, matching task completion's lock order. It rechecks the actor, API scope and task deletion, then reads the current grant version and lease. Credential and lease expiry are checked against the clock after that final read. Withdrawal or rotation committed before that release decision discards the result. An already-authorized response cannot be recalled after release. No lock spans GitHub I/O, and no broader token is substituted.
The executor supplies the grant token explicitly and disables ambient `.netrc` credentials. The shared request class selects the environment proxy for each URL, preserving proxy authentication and `NO_PROXY` exclusions. It refuses redirects before reading their bodies and disables automatic connection retries so every dispatch passes admission once.

The proxy API route is optional. Deployment still needs a private TLS path for this endpoint, the executor's outbound network policy and a sandbox client.
Before enabling it, deploy the dedicated private listener, verify its network isolation, and prove that public ingress cannot reach it. No current deployment or sandbox client uses this entrypoint.
Deploy the new cleanup code everywhere before enabling API grant publication; older workers only clear Git credentials.

### GitHub API proxy route

```text
Guest POST /v1/github/read + run capability
  -> isolated relay -> mTLS regional proxy
  -> signed request over private TLS -> dedicated Django executor
  -> shared GitHub budget -> GitHub with the stored API credential
```

The proxy authenticates the run, limits concurrency and records admission and completion.
The Django executor owns API credential injection, current permissions, shared GitHub budgets and result filtering.
Keeping those checks beside the upstream request avoids a second permission and quota implementation in Go.
Workers still mint and refresh API credentials. The sandbox receives none of them.
Git clone/fetch continues to use the separate Go adapter.

Set `github_read` in the proxy configuration to enable the route:

```json
{
  "github_read": {
    "executor_url": "https://github-executor.example.com",
    "signing_key_file": "/run/egress/github-executor-keys",
    "ca_file": "/run/egress/github-executor-ca.pem",
    "request_timeout_seconds": 15
  }
}
```

The signing file contains the dedicated executor keys, comma-separated and newest first, matching `AGENT_EGRESS_GITHUB_JWT_SECRETS`.
The executor URL must be a fixed HTTPS origin with an explicit CA bundle. The client verifies its certificate, ignores ambient HTTP proxies and refuses redirects.
Reload replaces the signing key and CA while keeping active concurrency limits.

Only JSON `pull_request_get` and `pull_request_list` requests are accepted, with the fields described above.
The proxy replaces guest authentication with a service JWT bound to the exact request bytes, team, run, execution, repository and operation.
Guest cookies and other headers never reach the executor. Responses are capped at 2 MiB; upstream error bodies and headers are discarded except for a bounded numeric `Retry-After`.

Each replica admits at most four API requests, with one per team, from upload through response delivery.
Uploads are capped at 4 KiB and three seconds. The executor request timeout must be shorter than the proxy request timeout and at most 30 seconds; capability and lease expiry can shorten it further.
Cancellation closes the executor request. Before returning a result, the proxy verifies run authority again within the registry cache's existing lease bound.
Omitting `github_read` leaves the route disabled. These process-level tests do not establish deployment isolation or cloud performance.

## Registration and time

`Lookup` receives the verified team, run and execution IDs and returns their current registration.
The registry cache serves entries within their authorization lease; reads cannot extend that lease.
A missing run returns `ErrUnauthorized`; lookup failures and timeouts return `ErrUnavailable`.
The regional handler returns HTTP 503 for unavailable authorization and counts it separately from rejected identities, without token values or per-run metric labels.

`LookupTimeout` must be positive. An earlier request deadline wins, and lookup code must honor cancellation.
The verifier rejects late results.
`ClockSkew` allows drift for issued-at and not-before times; zero allows none.
Tests allow three seconds. Capability, certificate-chain and lease expiry stay strict, even on reused TLS connections.

### Tasks registration

Trusted workers use `AgentEgressRegistry` in `backend/logic/services/agent_egress.py` to register, renew, revoke and issue capabilities.
Registration binds one execution to its team, actor, relay key, exact hostname and region, with a 30-second lease.
It also binds the execution to its sandbox. Lookup, renewal and capability issuance check that the run still owns that sandbox. Standalone development probes use their saved execution state; registrations without a sandbox binding are denied.
Workers must save the new sandbox binding before registering its execution. Registration rejects a sandbox that the run does not yet own. Saving the same binding again leaves the registration active.
It keeps the run's exact team ID, including for child environments.
Reads and registration retries do not renew it. Renewal requires a live lease; an expired or revoked execution cannot be reused.
Replacement requires the previous execution ID and keeps the old registration revoked.
Workers recover that ID through `latest`, which includes expired and revoked registrations but cannot authorize requests.
The registry assigns actor epochs under the run lock: one for the first execution, increasing on each replacement and unchanged on retries.
Cancellation requests stop lookup, renewal and issuance even before the run reaches a terminal status.
The Tasks workflow stops its egress child before writing a terminal status. Renewal and probe activities also recognize cancellation requests and terminal statuses, so a run ending during either operation retains its reason. If an activity observes a stopped run first, the child completes cleanup with reason `cancelled`; an actual Temporal cancellation ends the child as cancelled. Missing, revoked or expired authority on a live run still fails the child.
Failed probe rounds emit `agent_egress_probe_failed` with their status counts before checking whether the run ended. A normal child completion does not erase that failure evidence.

Changing or clearing the run's sandbox, or preparing a cloud resume, revokes its existing registration in the same transaction. If revocation fails, the state change fails too: otherwise restoring earlier run state could revive the old registration. Unrelated state updates do not access the egress table.

Sandbox cleanup revokes matching registrations before contacting the provider; delayed cleanup of an old sandbox leaves its replacement alone. A revocation failure is logged and provider teardown still runs. Connection metadata stays in run state until cleanup succeeds; strict cleanup reports the failure for retry. A later retry can revoke and clear that state even when the VM is already gone. The proxy can still use a cached lease until its existing deadline.

Registrations created before sandbox binding was added remain unbound and are denied, even if their stored `revoked` flag is false. In-flight development probes need a fresh execution after deployment. Replacement revokes the old row without inventing a historical revocation timestamp.

These checks apply to the current development enrollment path. Production enrollment still needs regional deployment, private registry access and managed certificate issuance and renewal. They do not route agent traffic through the proxy or remove agentsh.

Capabilities last five minutes, with `iss=posthog:tasks`, `aud=posthog:agent_egress`, `sub` set to the run ID and a separate `execution_id`.
Issuance checks current registration and pins the signing key in the run's existing `sandbox_jwt_kid` state.
A removed pinned key stops issuance instead of silently changing the signer.

The read-only route is:

```text
GET /api/projects/{team_id}/internal/agent_egress/runs/{run_id}/executions/{execution_id}
```

It uses a separate service JWT with audience `posthog:agent_egress_registry`, `operation=lookup`, and matching `team_id`, `sub`, `execution_id` and `region` claims.
Include integer `iat` and `exp`, at most 30 seconds apart.
Configure `AGENT_EGRESS_REGION` and dedicated `AGENT_EGRESS_REGISTRY_JWT_SECRETS` independently per region; keys are comma-separated, newest first. Both default to empty.
Guest capabilities cannot call this route. Missing or inactive registrations return 404; no write route is exposed.
Registry clients must treat 401/403 as service-authentication failures, not revoked guest authority, and report them as unavailable.
The `/internal/` route also needs private ingress when the service is deployed.

### Registry client and cache

`registry.New` takes a fixed HTTPS origin, region, active registry signing key and lookup timeout.

For a registry in the same Kubernetes cluster, `registry_allow_cluster_http: true` permits
HTTP to a fully qualified `<service>.<namespace>.svc.cluster.local` origin. It is off by
default. This sends lookup tokens and responses without transport encryption; the hostname
check is not a network boundary. Use it only with trusted cluster networking and an enforced
L7 policy that limits the destination pods, port, method and registry path. Keep HTTPS for
other origins. The registry must serve this internal endpoint over HTTP without an
HTTP-to-HTTPS redirect. Django's `SECURE_SSL_REDIRECT` can cause such a redirect; keep
HTTPS unless the internal route is configured to accept HTTP. The client refuses
redirects in both modes and reports them as unavailable.

It signs each lookup with a scoped 30-second service JWT and checks the response's team, run, execution and region.
It refuses redirects, limits response bodies to 16 KiB and honors cancellation through body reads.
It drains small error bodies within those same limits so HTTP/1.1 connections can be reused.
Only a 404 or an explicitly revoked registration returns `ErrUnauthorized`; transport, service-authentication and invalid-response failures return `ErrUnavailable`.
The default transport connects directly to the configured registry, without an environment proxy.

Wrap `client.Lookup` with `registry.NewCache` and pass `cache.Lookup` to the verifier.
Set both the maximum cached entries and concurrent registry lookups.
The cache uses team, run and execution as its key, evicts the least recently used entry at capacity, and shares concurrent lookups for one key.
Each cache belongs to one regional client.

Active entries refresh on the first request after 19–21 seconds, or earlier when
needed to leave two lookup budgets before the cache's local expiry cutoff, but never
sooner than one second after the lookup that filled them. A margin larger than the
cache's own lifetime is capped, so `lookup_timeout_seconds=14` still serves reads from
cache instead of refreshing on every request.
That request waits for the lookup; other requests can use the still-valid entry.
An unavailable registry leaves the current lease usable and schedules the next refresh attempt at least one second later.
That retry delay survives lease expiry; requests then return unavailable until the retry is due.
Denials and failures share the cache's entry limit and eviction policy.
A 404 clears cached authority immediately and caches the denial for one second.
An unavailable result can preserve an existing live lease, but cannot create or extend one.
Cache misses fail with `ErrUnavailable` when lookup capacity is full.
The request that starts a lookup supplies its deadline; if it is cancelled, waiting callers must retry.

The cache stops using a lease three seconds before its absolute expiry and caps local validity at 27 seconds from lookup start.
An elapsed-time deadline prevents backward clock changes from extending that window.
Wall-clock drift beyond three seconds from the process's elapsed clock stops lookups until the clock recovers or the cache is recreated after clock synchronization.
Workers still renew the 30-second registration lease separately.
There is no push invalidation yet, so cached authorization can survive revocation for the remainder of its lease.

### Verification keys

Export the public `kid` → PEM bundle from the repository root:

```bash
python manage.py export_sandbox_jwt_public_keys > sandbox-jwt-public-keys.json
```

The export includes all configured signing keys' public halves and any explicit verification keys.
`identity.ParseKeyBundle` accepts RSA public keys only. Private signing keys stay with the issuer.
Publish the new public key before switching signing keys, and keep the old key while pinned runs still use it.
Mount the bundle through `verification_keys_file`; SIGHUP reloads it without restarting the proxy.
Launch integration must revoke the old registration before resume or restore, then register the new execution and relay key.

## General forwarding decision

The planned general forwarding path is a transparent TLS relay for eligible Modal cohorts. It is not implemented here.
A new sidecar binary will accept raw TLS on TCP/443 and run the adapter handler on a separate internal HTTP port.
Both use the same registered execution and relay key.

```text
Adapter client -> sidecar HTTP handler -> regional adapter -> managed upstream
HTTPS client   -> Modal TCP/443 route  -> sidecar TLS relay -> regional tunnel -> public upstream
```

The relay reads a size-limited ClientHello, takes the destination from SNI and forwards the original TLS bytes through a CONNECT tunnel to the regional service.
The outer TLS connection uses the run hostname and mTLS key. A worker supplies a renewable capability in `Proxy-Authorization`, bound to that key: raw TLS cannot carry the guest's capability header.
The sidecar holds this capability, but no managed upstream credentials.

CONNECT names the destination, not the run hostname.
The regional handler must verify the run and key, check the destination and public IPs, and match inner SNI to the CONNECT target before forwarding.
The adapter's Host-equals-run-hostname check needs a different form here.
Tunnels close on revocation or lease expiry, emit connection-level audit and never send proxy auth upstream.

Destinations that use managed credentials, including known aliases, must go through adapters and stay blocked on tunnels.
An encrypted tunnel cannot check HTTP Host, paths or bodies, or stop domain fronting through an allowed shared endpoint. Workloads needing those checks need a route that can inspect HTTP. See [Modal's inspection example](https://modal.com/docs/examples/sidecar_traffic_routing#block-domain-fronting).
Managed Git/GitHub operations still need adapters. Proxy-aware clients can also use explicit CONNECT for general forwarding, without an adapter per destination.

### Modal cohort configuration

Set `proxy_traffic_via_sidecar` to the relay sidecar name and `outbound_cidr_allowlist=[]` on the main sandbox.
Modal redirects TCP/443 despite the empty CIDR allowlist. Other public ports stay blocked, and traffic stops if the sidecar is absent.
This mode cannot also use `block_network`, a domain allowlist, Modal Proxy or Outbound Policy.
Restrict the sidecar's own egress to the regional endpoint; its default is open.
This needs a separate launch profile. See [Modal sidecar routing](https://modal.com/docs/guide/sandbox-sidecars#routing-https-traffic-through-a-sidecar).

Only TCP/443 is covered; the original destination IP is unavailable. Reject missing or encrypted SNI initially.
Git over SSH, plaintext HTTP, other ports and QUIC need separate support. DNS still bypasses this path. See [Modal networking](https://modal.com/docs/guide/sandbox-networking).

Before rollout, test provider isolation, sidecar loss/replacement, blocked direct access and sandbox restore.
Check Git HTTPS, npm, pip and browsers, including redirects and blocked managed destinations.
Local tests do not prove any of these provider or client behaviors.

## Local verification

From the repository root:

```bash
go -C products/tasks/services/egress-proxy test -race ./...
```

Go tests use generated keys and an in-memory registry. A shared synthetic fixture checks that Python issuance matches Go verification.
Tasks tests cover registration, renewal, replacement, revocation, scoped lookup and key rotation.
The transport tests cover identity binding, reused HTTP/2 connections, expiry, lookup failures, clock skew and stalled uploads.
Guest-to-relay traffic uses plain HTTP on loopback; only relay-to-service TLS is tested. The deployed private bridge still needs isolation tests.
Tests use no Modal sandbox or upstream credentials. Task launches are unchanged.
