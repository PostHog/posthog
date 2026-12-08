# connector-gateway-router

An Arrow Flight router in front of the connector-gateway worker pods.
Callers send `DoAction` and `ListActions` to the router's Service.
The router checks each call's token and its team's concurrency cap, picks a worker pod, and passes the call through.
It hashes the request body to check the token, and reads only the body's `contract_version`.

Every other Flight method answers `UNIMPLEMENTED`.

## Startup

The router refuses to start without token keys for the gate that checks callers (`CONNECTOR_GATEWAY_JWT_SECRETS`), with TLS or without it.
`CONNECTOR_GATEWAY_INSECURE_DEV=1` lifts that, for local development only; it stays 0 in every deployment.
With token keys set, the router checks tokens also in that mode. Without them, it admits every call and retries no call that a worker may have started.

## Transport

The default deployment uses plaintext gRPC inside the cluster, for the listener and for the channels to the workers.
In-cluster TLS is deferred to an infra-wide review. Until then, the controls are network policies (the router is reachable only from web-django, the workers only from the router) and the short-lived signed per-request tokens that both the router and the worker check.

TLS is optional and set by config only:

- `GRPC_TLS_CERT_PATH` and `GRPC_TLS_KEY_PATH` turn on TLS for the listener.
- `WORKER_TLS_CA_PATH` and `WORKER_TLS_SERVER_NAME` turn on TLS to the workers.
- Neither of a pair means plaintext on that side. One of a pair without the other is a startup error.
- `CONNECTOR_GATEWAY_INSECURE_DEV` has no effect on TLS.

At startup the router logs one line with the transport of each side, and sets `connector_router_transport_tls{side="listener"|"upstream"}` to 1 for TLS and 0 for plaintext.

With TLS on:

- The router dials workers by pod IP, so it checks `WORKER_TLS_SERVER_NAME` on each worker certificate, not the address.
- The router reads the certificates at startup; it does not reload them.
- A TLS handshake on the listener must finish in 10 seconds, and at most 256 handshakes run at once.
- Every worker address must be `http://` or `https://`; the router dials it as `https://`.

## One call

1. The router rejects a request body above `MAX_REQUEST_BYTES` (1 MiB) with `INVALID_ARGUMENT`.
2. The router rejects, with `INVALID_ARGUMENT`, an action that the [contract table](#contract-table) does not list, in the Flight action type or in `x-connector-action`.
3. The `TokenGate` admits or refuses the call (`src/gate.rs`, [Authentication](#authentication), [Team caps](#team-caps)).
   Only then does the router parse the body: it rejects a `contract_version` outside the window that the table accepts with `INVALID_ARGUMENT`.
4. The router sets the deadline (`src/deadline.rs`).
   The budget is `grpc-timeout`, then `x-connector-deadline-ms`, then the action's default timeout from the contract table.
   The action's hard cap and `MAX_DEADLINE_MS` both limit it.
   The router keeps back `DEADLINE_MARGIN_MS`, so its `DEADLINE_EXCEEDED` reaches the caller before the caller's own timer fires.
5. Up to three attempts (`src/attempt.rs`, [Retries](#retries)). One attempt:
   - Pick a worker by weighted power-of-two-choices on in-flight calls per slot (`WORKER_SLOTS`).
   - Send the call with the allowlisted headers (`authorization`, `x-connector-action`, `x-connector-idempotent`, `x-request-id`).
     The router sends the time that is left both as `grpc-timeout` and as `x-connector-deadline-ms`, because a pyarrow Flight server cannot read `grpc-timeout`.
   - Wait for the first item of the response stream.
     The router replies to the caller only after that, so a retry can still send the call to another worker.
   - Each attempt goes to a worker that the call has not tried, and sends the time left at that moment.
6. The router relays the rest of the stream.
   It applies the deadline to each item and stops above `MAX_RESPONSE_BYTES` (16 MiB) with `RESOURCE_EXHAUSTED`.
   At the deadline it also drops the results it queued for a caller that stopped reading.

An attempt ends in one of four outcomes:

| Outcome            | Meaning                                                                         | Caller sees                                                           |
| ------------------ | ------------------------------------------------------------------------------- | --------------------------------------------------------------------- |
| `Delivered`        | The worker answered with a stream.                                              | The stream.                                                           |
| `Refused`          | The worker answered with an error status.                                       | The worker's code and message.                                        |
| `Bounced`          | No worker started the call: no worker, connect failed, HTTP/2 stream refused, or the worker refused it. | After the retries: `UNAVAILABLE`, `RESOURCE_EXHAUSTED` or `DEADLINE_EXCEEDED`, with `x-connector-attempt: bounced`. |
| `PossiblyApplied`  | The call was sent, and then the connection broke, the deadline passed, the response went above the limit, or the worker answered an unmarked `UNAVAILABLE`. | `UNAVAILABLE`, `DEADLINE_EXCEEDED` or `RESOURCE_EXHAUSTED`, with `x-connector-attempt: possibly_applied`. |

A worker refuses a call before it starts it with the code `UNAVAILABLE` (or `RESOURCE_EXHAUSTED`) and the status details `connector-gateway-refused:busy` or `connector-gateway-refused:draining`.
A pyarrow worker raises `FlightUnavailableError(message, b"connector-gateway-refused:busy")`: pyarrow sends `extra_info` as the status details.
Without the marker, the router cannot tell a refusal from a failure after the worker started, so the call counts as possibly applied.

## Retries

`ConnectorRouter::forward` in `src/service.rs` is the only place that may send a call twice.
A call gets at most 3 attempts (`MAX_ATTEMPTS`), the first one included.
Each retry goes to a worker that the call has not tried, with the time left before the deadline.

| Outcome of an attempt                                          | Retry?                                                       | Caller sees when the router stops                                   |
| -------------------------------------------------------------- | ------------------------------------------------------------ | ------------------------------------------------------------------- |
| `Delivered`                                                    | No.                                                          | The stream.                                                         |
| `Refused`: the worker's own error, also an unmarked `RESOURCE_EXHAUSTED` | No, never.                                         | The worker's code and message.                                      |
| `Bounced`: connect failed, stream refused, or the worker refused the call with the refusal marker | Yes, for any action: no worker started it. | `UNAVAILABLE`, or `RESOURCE_EXHAUSTED` when the last worker was busy, with `x-connector-attempt: bounced`. |
| `Bounced`: no worker is routable                               | No, there is nothing to try.                                 | `UNAVAILABLE`, `bounced`.                                           |
| `Bounced`: the deadline passed before the send                 | No.                                                          | `DEADLINE_EXCEEDED`, `bounced`.                                     |
| `PossiblyApplied`: the connection broke after the send, or the worker answered an unmarked `UNAVAILABLE` | Only when the action is idempotent (see below). | `UNAVAILABLE`, `x-connector-attempt: possibly_applied`.    |
| `PossiblyApplied`: the deadline passed, or the response went above the limit | No.                                      | `DEADLINE_EXCEEDED` or `RESOURCE_EXHAUSTED`, `possibly_applied`.    |

An action is idempotent only when the gate verified it and the [contract table](#contract-table) marks it idempotent.
The token gate verifies the `action` claim of the signed token.
`x-connector-idempotent: false` makes one call non-idempotent. The header is not signed, so it can never make a call idempotent.
The open gate of insecure development mode verifies no action, so no call counts as idempotent there.

Once an attempt may have run the call, the call stays possibly applied.
A later bounce returns the earlier `possibly_applied` error, and a later worker error carries `x-connector-attempt: possibly_applied`.

The router also stops when the deadline has passed, or when no untried worker is left.

## Contract table

`src/contract_table.rs` is generated from `ACTIONS` in `products/warehouse_sources/backend/connector_gateway/contract/table.py`. Do not edit it.
Regenerate it with `python -m products.warehouse_sources.backend.connector_gateway.contract.generate_rust`.
`test_contract_table.py` in the contract package fails when the file is stale.

The router reads everything about the contract from it (`src/contract.rs`):

- the action names; the router refuses any other action,
- the idempotent flag of each action, for the retries,
- the default timeout and the hard cap of each action, for the deadline,
- the accepted contract versions, the current one and the one before it,
- the size limits: `MAX_REQUEST_BYTES` and `MAX_RESPONSE_BYTES` must not be above the table's,
- the header names.

The largest budget the router accepts is the longest hard cap in the table, so the two cannot drift.
`MAX_DEADLINE_MS` can only lower it: a higher value is a startup error, and a lower one logs a warning at startup.
`GRPC_GRACEFUL_SHUTDOWN_SECS` and `WORKER_DRAIN_TIMEOUT_MS` must be at least that budget.

The router reads only the body's `contract_version`, with the rules of the contract's decoder: it must be a JSON integer, so a missing, string, float, boolean or `null` version is refused, never defaulted.

## Authentication

Django mints one token per call with `ScopedServiceJwtPurpose`, and the worker checks it again.
`products/warehouse_sources/backend/connector_gateway/token.py` defines it, and `src/auth.rs` checks it with the same rules as PyJWT there:

- `authorization: Bearer <token>`. The scheme is case-insensitive.
- HS256, signed with one of the keys in `CONNECTOR_GATEWAY_JWT_SECRETS`. Any listed key verifies, so a key can rotate.
  The router refuses to start with a key shorter than 32 bytes. Make every key, rotation keys too, from at least 32 random bytes.
- A second value of `authorization`, `x-connector-action` or `x-request-id` is refused, because the router forwards every value.
- Audience `posthog:connector_gateway`, as a string or in a list.
- No leeway: the token has expired when `exp <= now`. An `nbf` or `iat` in the future is refused.
- The claims `exp`, `aud`, `team_id` (an integer), `action`, `request_id` and `body_sha256` (strings) are required.
- For `DoAction`, `action` must equal both `x-connector-action` and the Flight action type, `request_id` must equal `x-request-id`, and `body_sha256` must be the lowercase hex sha256 of the exact body bytes.
- `ListActions` has no request id or body. It needs a token whose `action` is `flight.list_actions`, so a token minted for an action cannot list actions. Django mints no such token today.

A call that fails any check gets `UNAUTHENTICATED` and never reaches a worker.
The router has no team header: `team_id` comes from the token, and the worker checks it against the body.
`tests/fixtures/python_token.json` holds a token that the Python code minted, and `tests/gate.rs` verifies it.

The token check, the team caps and the retry rules do not depend on the transport ([Transport](#transport)).

## Team caps

Each replica counts the calls each team has in flight.
A call holds its slot from admission until the worker's stream has ended and the caller has read every result, or until the deadline.
A caller that disconnects does not free the slot early: the router reads and drops the rest of the worker's stream first.
Those dropped results count against `MAX_RESPONSE_BYTES`. Above it the router stops reading and frees the worker, but the slot stays taken until the deadline.
A caller that stops reading cannot keep the slot past the deadline either: the response body holds no slot.
The cap of a team is `TEAM_CONCURRENCY_CAP` divided by `ROUTER_REPLICAS`, rounded down.
`TEAM_CONCURRENCY_OVERRIDES` sets other regional caps for single teams. A cap of 0 refuses every call of the team.
A positive cap below `ROUTER_REPLICAS` is refused at startup, so the replicas together never admit more than the regional cap.
The bound holds only while `ROUTER_REPLICAS` is the real replica count. Change both together.
A call above the cap gets `RESOURCE_EXHAUSTED` with `x-connector-attempt: bounced` before any work, so the caller can send it again later.

## Errors

| Code                 | `x-connector-attempt` | Cause                                                                                   |
| -------------------- | --------------------- | --------------------------------------------------------------------------------------- |
| `UNAUTHENTICATED`    | none                  | The token is missing or fails a check.                                                  |
| `RESOURCE_EXHAUSTED` | `bounced`             | The team is at its cap, or the last worker tried was busy.                              |
| `RESOURCE_EXHAUSTED` | `possibly_applied`    | The response is above `MAX_RESPONSE_BYTES`.                                             |
| `RESOURCE_EXHAUSTED` | none                  | The worker's own answer, without the refusal marker.                                     |
| `INVALID_ARGUMENT`   | none                  | The request body is above `MAX_REQUEST_BYTES`, the action is not in the contract table, or the contract version is not accepted. |
| `UNAVAILABLE`        | `bounced`             | No worker took the call after the retries. Safe to send again.                          |
| `UNAVAILABLE`        | `possibly_applied`    | A worker may have started the call, and the action is not idempotent, or no other worker took it. |
| `DEADLINE_EXCEEDED`  | `bounced` or `possibly_applied` | The deadline passed before or after the send.                                 |
| Any other            | none                  | The worker's own answer.                                                                |
| Any other            | `possibly_applied`    | The worker's own answer to a retry, after an earlier attempt that may have run the call. |

## Workers

Discovery watches the EndpointSlices of `WORKER_SERVICE_NAME` in `WORKER_NAMESPACE` and keeps the `common-worker-routing` registry in sync.
A worker that leaves the pool drains: it gets no new calls, and its calls in flight finish.
A reaper runs every second, removes drained workers, and closes their clients.

The registry marks a worker Unhealthy after `WORKER_PROBE_FAILURE_THRESHOLD` failed probes, or when too many calls fail (`WORKER_PASSIVE_*`).
Busy, draining and timed-out calls do not count as failures.
Only a successful probe brings a worker back.
With worker TLS on, the probe is the `health` Flight action over the same TLS channel as the calls.
Without it, the probe is `GET http://{worker ip}:{HEALTH_PROBE_PORT}{HEALTH_PROBE_PATH}`. `HEALTH_PROBE_MODE` overrides the choice.

`/_readiness` on `METRICS_PORT` is 200 only while at least one worker can take a call.

## Configuration

| Variable                          | Default                    | Meaning                                                             |
| --------------------------------- | -------------------------- | ------------------------------------------------------------------- |
| `GRPC_ADDRESS`                    | `127.0.0.1:8815`           | Flight server address. Loopback by default; a deployment sets `0.0.0.0:8815`. |
| `METRICS_PORT`                    | `8001`                     | `/_readiness`, `/_liveness`, `/metrics`.                            |
| `WORKER_DISCOVERY_MODE`           | `endpointslice`            | `endpointslice` or `static`.                                        |
| `WORKER_URLS`                     | empty                      | Comma-separated worker URLs, static mode only.                      |
| `WORKER_SERVICE_NAME`             | `connector-gateway-worker` | Worker Service to watch.                                            |
| `WORKER_NAMESPACE`                | the pod's namespace        | Namespace of the worker Service.                                    |
| `WORKER_PORT`                     | `8815`                     | Flight port on the worker pods.                                     |
| `WORKER_SLOTS`                    | `8`                        | Calls one worker runs at once.                                      |
| `HEALTH_PROBE_MODE`               | `auto`                     | `auto`, `http` or `flight`. `auto` is `flight` with worker TLS, else `http`. |
| `HEALTH_PROBE_PORT`               | `8001`                     | Worker HTTP port of the readiness path (`CONNECTOR_GATEWAY_HTTP_PORT` on the worker). |
| `HEALTH_PROBE_PATH`               | `/_readiness`              | Worker readiness path.                                              |
| `WORKER_PROBE_INTERVAL_MS`        | `1000`                     | Probe interval. A probe times out after half of it.                 |
| `WORKER_PROBE_FAILURE_THRESHOLD`  | `2`                        | Failed probes that make a worker Unhealthy.                         |
| `WORKER_DEAD_DECLARATION_MS`      | `30000`                    | Unhealthy time after which a worker counts as dead.                 |
| `WORKER_PASSIVE_WINDOW_MS`        | `10000`                    | Window of call outcomes for the passive signal.                     |
| `WORKER_PASSIVE_ERROR_THRESHOLD`  | `0.5`                      | Error rate that moves a worker toward Unhealthy.                    |
| `WORKER_PASSIVE_MIN_SAMPLES`      | `5`                        | Outcomes needed before the error rate counts.                       |
| `WORKER_DEGRADED_HOLD_MS`         | `2000`                     | Time in Degraded before Healthy.                                    |
| `WORKER_MIN_STATE_DURATION_MS`    | `1000`                     | Minimum time between state changes.                                 |
| `WORKER_DRAIN_TIMEOUT_MS`         | `115000`                   | Longest time a departed worker may finish its calls.                |
| `WORKER_CONNECT_TIMEOUT_MS`       | `1000`                     | Connect timeout to a worker.                                        |
| `WORKER_KEEPALIVE_INTERVAL_SECS`  | `0`                        | HTTP/2 keepalive to workers, 0 to turn it off. Off because a gRPC C++ server answers frequent pings on a quiet call with `GOAWAY: too_many_pings`; TCP keepalive stays on. |
| `WORKER_KEEPALIVE_TIMEOUT_SECS`   | `10`                       |                                                                     |
| `DEFAULT_DEADLINE_MS`             | `30000`                    | Budget of a `ListActions` call without a deadline header. `DoAction` uses the action's default timeout. |
| `MAX_DEADLINE_MS`                 | the table's longest hard cap (110 s) | Lowers the largest budget the router accepts; it cannot raise it. At most the drain timeout and the graceful shutdown. |
| `DEADLINE_MARGIN_MS`              | `50`                       | Time kept back from the caller's budget.                            |
| `MAX_REQUEST_BYTES`               | `1048576`                  | Request body limit. At most the contract table's.                   |
| `MAX_RESPONSE_BYTES`              | `16777216`                 | Response limit, summed over the stream. At most the contract table's. |
| `GRPC_MAX_CONNECTION_AGE_SECS`    | `300`                      | Close caller connections after this long, so callers rebalance.     |
| `GRPC_KEEPALIVE_INTERVAL_SECS`    | `30`                       | HTTP/2 keepalive to callers, 0 to turn it off.                      |
| `GRPC_KEEPALIVE_TIMEOUT_SECS`     | `10`                       |                                                                     |
| `GRPC_GRACEFUL_SHUTDOWN_SECS`     | `115`                      | Time calls in flight get after shutdown starts.                     |
| `GLOBAL_SHUTDOWN_TIMEOUT_SECS`    | `125`                      | Bound on the whole shutdown. Keep it below the pod's grace period.  |
| `GRPC_TLS_CERT_PATH`              | empty                      | PEM certificate chain of the Flight server. With the key, the listener serves TLS. |
| `GRPC_TLS_KEY_PATH`               | empty                      | PEM private key of the Flight server.                               |
| `WORKER_TLS_CA_PATH`              | empty                      | PEM CA bundle that signs the worker certificates. With the server name, the router dials workers over TLS. |
| `WORKER_TLS_SERVER_NAME`          | empty                      | Name every worker certificate must carry.                           |
| `CONNECTOR_GATEWAY_INSECURE_DEV`  | `0`                        | `1` starts without a gate that checks callers when `CONNECTOR_GATEWAY_JWT_SECRETS` is empty. Local development only. No effect on TLS. |
| `CONNECTOR_GATEWAY_JWT_SECRETS`   | none, required             | Token keys, comma-separated, newest first. The same value as Django and the worker. Required unless `CONNECTOR_GATEWAY_INSECURE_DEV` is set. |
| `TEAM_CONCURRENCY_CAP`            | `60`                       | Calls one team may have in flight in the region. 0 or at least `ROUTER_REPLICAS`. |
| `ROUTER_REPLICAS`                 | `3`                        | Router replicas in the region. Each one enforces the cap divided by this. |
| `TEAM_CONCURRENCY_OVERRIDES`      | empty                      | Regional caps of single teams: `team_id:cap`, comma-separated.      |

In EndpointSlice mode the pod's service account needs `get`, `list` and `watch` on `endpointslices` (`discovery.k8s.io`) in the worker namespace.

## Metrics

- `connector_router_requests_total{method,action,outcome}` and `connector_router_request_duration_seconds{method,action,outcome}`.
  `action` is one of the actions of the contract table or `health`, else `unknown`.
- `connector_router_ready_backends`: workers that can take a call.
- `connector_router_transport_tls{side}`: 1 when the listener or the upstream side uses TLS, 0 for plaintext.
- `connector_router_backend_calls_total{worker}` and `connector_router_backend_in_flight{worker}`.
- `connector_router_response_bytes{method}`.
- `connector_router_retries_total{reason}`: attempts after the first, by the outcome of the attempt before (`bounced_*` or `possibly_applied`).
- `connector_router_auth_failures_total{reason}`: calls refused with `UNAUTHENTICATED`, by check (`missing_token`, `bad_signature`, `expired`, `body_mismatch` and so on).
- `connector_router_cap_rejections_total`: calls refused at a team cap. It has no team label, to keep the series count fixed. A warning names the team, at most once a second.
- The registry metrics from `common-worker-routing`, with the prefix `connector_router`.
- `grpc_server_*` from `common-grpc`. The router removes `x-client-name` and maps any path that is not a Flight method to one `unknown` path first, so callers cannot add series.

## Tests

`cargo test -p connector-gateway-router` runs the unit tests and the tests that drive the router against fake Rust Flight workers: `tests/router.rs`, `tests/retries.rs`, `tests/gate.rs`, `tests/contract.rs` and `tests/tls.rs`.
The TLS tests make a throwaway CA at run time.

`tests/pyarrow.rs` drives the router against a real pyarrow Flight server (`tests/pyarrow_worker.py`). It is ignored by default:

```sh
PYARROW_PYTHON=/path/to/python-with-pyarrow cargo test -p connector-gateway-router --test pyarrow -- --ignored
```
