# connector-gateway-router

An Arrow Flight router in front of the connector-gateway worker pods.
Callers send `DoAction` and `ListActions` to the router's Service.
The router checks each call's token and its team's concurrency cap, picks a worker pod, and passes the call through.
It hashes the request body to check the token, but never parses it.

Every other Flight method answers `UNIMPLEMENTED`.

## One call

1. The router rejects a request body above `MAX_REQUEST_BYTES` (1 MiB) with `INVALID_ARGUMENT`.
2. The `TokenGate` admits or refuses the call (`src/gate.rs`, [Authentication](#authentication), [Team caps](#team-caps)).
3. The router sets the deadline (`src/deadline.rs`).
   The budget is `grpc-timeout`, then `x-connector-deadline-ms`, then `DEFAULT_DEADLINE_MS`, capped at `MAX_DEADLINE_MS`.
   The router keeps back `DEADLINE_MARGIN_MS`, so its `DEADLINE_EXCEEDED` reaches the caller before the caller's own timer fires.
4. Up to three attempts (`src/attempt.rs`, [Retries](#retries)). One attempt:
   - Pick a worker by weighted power-of-two-choices on in-flight calls per slot (`WORKER_SLOTS`).
   - Send the call with the allowlisted headers (`authorization`, `x-connector-action`, `x-connector-idempotent`, `x-request-id`).
     The router sends the time that is left both as `grpc-timeout` and as `x-connector-deadline-ms`, because a pyarrow Flight server cannot read `grpc-timeout`.
   - Wait for the first item of the response stream.
     The router replies to the caller only after that, so a retry can still send the call to another worker.
   - Each attempt goes to a worker that the call has not tried, and sends the time left at that moment.
5. The router relays the rest of the stream.
   It applies the deadline to each item and stops above `MAX_RESPONSE_BYTES` (16 MiB) with `RESOURCE_EXHAUSTED`.

An attempt ends in one of four outcomes:

| Outcome            | Meaning                                                                         | Caller sees                                                           |
| ------------------ | ------------------------------------------------------------------------------- | --------------------------------------------------------------------- |
| `Delivered`        | The worker answered with a stream.                                              | The stream.                                                           |
| `Refused`          | The worker answered with an error status.                                       | The worker's code and message.                                        |
| `Bounced`          | No worker started the call: no worker, connect failed, HTTP/2 stream refused, or the worker refused it. | After the retries: `UNAVAILABLE`, `RESOURCE_EXHAUSTED` or `DEADLINE_EXCEEDED`, with `x-connector-attempt: bounced`. |
| `PossiblyApplied`  | The call was sent, then the connection broke or the deadline passed.            | `UNAVAILABLE` or `DEADLINE_EXCEEDED`, with `x-connector-attempt: possibly_applied`. |

A worker refuses a call before it starts it with `UNAVAILABLE` (busy or draining) or `RESOURCE_EXHAUSTED` (busy).
pyarrow has no exception that maps to `RESOURCE_EXHAUSTED`, so a pyarrow worker raises `FlightUnavailableError` for both.

## Retries

`ConnectorRouter::forward` in `src/service.rs` is the only place that may send a call twice.
A call gets at most 3 attempts (`MAX_ATTEMPTS`), the first one included.
Each retry goes to a worker that the call has not tried, with the time left before the deadline.

| Outcome of an attempt                                          | Retry?                                                       | Caller sees when the router stops                                   |
| -------------------------------------------------------------- | ------------------------------------------------------------ | ------------------------------------------------------------------- |
| `Delivered`                                                    | No.                                                          | The stream.                                                         |
| `Refused` (the worker's own error, any code but the two below) | No, never.                                                   | The worker's code and message.                                      |
| `Bounced`: connect failed, stream refused, worker `UNAVAILABLE` or `RESOURCE_EXHAUSTED` | Yes, for any action.                | `UNAVAILABLE`, or `RESOURCE_EXHAUSTED` when the last worker was busy, with `x-connector-attempt: bounced`. |
| `Bounced`: no worker is routable                               | No, there is nothing to try.                                 | `UNAVAILABLE`, `bounced`.                                           |
| `Bounced`: the deadline passed before the send                 | No.                                                          | `DEADLINE_EXCEEDED`, `bounced`.                                     |
| `PossiblyApplied`: the connection broke after the send         | Only when the call is idempotent (see below).                | `UNAVAILABLE`, `x-connector-attempt: possibly_applied`.             |
| `PossiblyApplied`: the deadline passed after the send          | No, the time is up.                                          | `DEADLINE_EXCEEDED`, `possibly_applied`.                            |

A call is idempotent only when `x-connector-idempotent` is `true` and the action is not in `NON_IDEMPOTENT_ACTIONS` (`src/service.rs`).
That list holds the actions that `ACTIONS` in `products/warehouse_sources/backend/connector_gateway/contract.py` marks with `idempotent=False`: the `webhook.*` writes and the `cdc.*` resource changes.
The token gate verifies the action, so the header alone cannot make a non-idempotent action retryable.
Keep the list the same as the contract.

The router also stops when the deadline has passed, or when no untried worker is left.
Then the caller gets the outcome of the last attempt that reached a worker.

## Authentication

Django mints one token per call with `ScopedServiceJwtPurpose`, and the worker checks it again.
`products/warehouse_sources/backend/connector_gateway/token.py` defines it, and `src/auth.rs` checks it with the same rules as PyJWT there:

- `authorization: Bearer <token>`. The scheme is case-insensitive.
- HS256, signed with one of the keys in `CONNECTOR_GATEWAY_JWT_SECRETS`. Any listed key verifies, so a key can rotate.
- Audience `posthog:connector_gateway`, as a string or in a list.
- No leeway: the token has expired when `exp <= now`. An `nbf` or `iat` in the future is refused.
- The claims `exp`, `aud`, `team_id` (an integer), `action`, `request_id` and `body_sha256` (strings) are required.
- For `DoAction`, `action` must equal both `x-connector-action` and the Flight action type, `request_id` must equal `x-request-id`, and `body_sha256` must be the lowercase hex sha256 of the exact body bytes.
- `ListActions` has no action, request id or body, so it needs only a valid token.

A call that fails any check gets `UNAUTHENTICATED` and never reaches a worker.
The router has no team header: `team_id` comes from the token, and the worker checks it against the body.
`tests/fixtures/python_token.json` holds a token that the Python code minted, and `tests/gate.rs` verifies it.

## Team caps

Each replica counts the calls each team has in flight, from admission until the response stream ends or the caller stops reading.
The cap of a team is `TEAM_CONCURRENCY_CAP` divided by `ROUTER_REPLICAS`, and at least 1.
`TEAM_CONCURRENCY_OVERRIDES` sets other regional caps for single teams. A cap of 0 refuses every call of the team.
A call above the cap gets `RESOURCE_EXHAUSTED` with `x-connector-attempt: bounced` before any work, so the caller can send it again later.

## Errors

| Code                 | `x-connector-attempt` | Cause                                                                                   |
| -------------------- | --------------------- | --------------------------------------------------------------------------------------- |
| `UNAUTHENTICATED`    | none                  | The token is missing or fails a check.                                                  |
| `RESOURCE_EXHAUSTED` | `bounced`             | The team is at its cap, or the last worker tried was busy.                              |
| `RESOURCE_EXHAUSTED` | none                  | The response is above `MAX_RESPONSE_BYTES`.                                             |
| `INVALID_ARGUMENT`   | none                  | The request body is above `MAX_REQUEST_BYTES`.                                          |
| `UNAVAILABLE`        | `bounced`             | No worker took the call after the retries. Safe to send again.                          |
| `UNAVAILABLE`        | `possibly_applied`    | The connection to the worker broke after the send, and the call is not idempotent.      |
| `DEADLINE_EXCEEDED`  | `bounced` or `possibly_applied` | The deadline passed before or after the send.                                 |
| Any other            | none                  | The worker's own answer.                                                                |

## Workers

Discovery watches the EndpointSlices of `WORKER_SERVICE_NAME` in `WORKER_NAMESPACE` and keeps the `common-worker-routing` registry in sync.
A worker that leaves the pool drains: it gets no new calls, and its calls in flight finish.
A reaper runs every second, removes drained workers, and closes their clients.

The registry marks a worker Unhealthy after `WORKER_PROBE_FAILURE_THRESHOLD` failed probes, or when too many calls fail (`WORKER_PASSIVE_*`).
Busy, draining and timed-out calls do not count as failures.
Only a successful probe brings a worker back.
The probe is `GET http://{worker ip}:{HEALTH_PROBE_PORT}{HEALTH_PROBE_PATH}` by default, or the `health` Flight action with `HEALTH_PROBE_MODE=flight`.

`/_readiness` on `METRICS_PORT` is 200 only while at least one worker can take a call.

## Configuration

| Variable                          | Default                    | Meaning                                                             |
| --------------------------------- | -------------------------- | ------------------------------------------------------------------- |
| `GRPC_ADDRESS`                    | `0.0.0.0:8815`             | Flight server address.                                              |
| `METRICS_PORT`                    | `8001`                     | `/_readiness`, `/_liveness`, `/metrics`.                            |
| `WORKER_DISCOVERY_MODE`           | `endpointslice`            | `endpointslice` or `static`.                                        |
| `WORKER_URLS`                     | empty                      | Comma-separated worker URLs, static mode only.                      |
| `WORKER_SERVICE_NAME`             | `connector-gateway-worker` | Worker Service to watch.                                            |
| `WORKER_NAMESPACE`                | the pod's namespace        | Namespace of the worker Service.                                    |
| `WORKER_PORT`                     | `8815`                     | Flight port on the worker pods.                                     |
| `WORKER_SLOTS`                    | `8`                        | Calls one worker runs at once.                                      |
| `HEALTH_PROBE_MODE`               | `http`                     | `http` or `flight`.                                                 |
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
| `WORKER_DRAIN_TIMEOUT_MS`         | `65000`                    | Longest time a departed worker may finish its calls.                |
| `WORKER_CONNECT_TIMEOUT_MS`       | `1000`                     | Connect timeout to a worker.                                        |
| `WORKER_KEEPALIVE_INTERVAL_SECS`  | `30`                       | HTTP/2 keepalive to workers, 0 to turn it off.                      |
| `WORKER_KEEPALIVE_TIMEOUT_SECS`   | `10`                       |                                                                     |
| `DEFAULT_DEADLINE_MS`             | `30000`                    | Budget of a call without a deadline header.                         |
| `MAX_DEADLINE_MS`                 | `60000`                    | Largest budget the router accepts. At most the drain timeout and the graceful shutdown. |
| `DEADLINE_MARGIN_MS`              | `50`                       | Time kept back from the caller's budget.                            |
| `MAX_REQUEST_BYTES`               | `1048576`                  | Request body limit.                                                 |
| `MAX_RESPONSE_BYTES`              | `16777216`                 | Response limit, summed over the stream.                             |
| `GRPC_MAX_CONNECTION_AGE_SECS`    | `300`                      | Close caller connections after this long, so callers rebalance.     |
| `GRPC_KEEPALIVE_INTERVAL_SECS`    | `30`                       | HTTP/2 keepalive to callers, 0 to turn it off.                      |
| `GRPC_KEEPALIVE_TIMEOUT_SECS`     | `10`                       |                                                                     |
| `GRPC_GRACEFUL_SHUTDOWN_SECS`     | `65`                       | Time calls in flight get after shutdown starts.                     |
| `GLOBAL_SHUTDOWN_TIMEOUT_SECS`    | `75`                       | Bound on the whole shutdown. Keep it below the pod's grace period.  |
| `CONNECTOR_GATEWAY_JWT_SECRETS`   | none, required             | Token keys, comma-separated, newest first. The same value as Django and the worker. |
| `TEAM_CONCURRENCY_CAP`            | `60`                       | Calls one team may have in flight in the region.                    |
| `ROUTER_REPLICAS`                 | `3`                        | Router replicas in the region. Each one enforces the cap divided by this. |
| `TEAM_CONCURRENCY_OVERRIDES`      | empty                      | Regional caps of single teams: `team_id:cap`, comma-separated.      |

In EndpointSlice mode the pod's service account needs `get`, `list` and `watch` on `endpointslices` (`discovery.k8s.io`) in the worker namespace.

## Metrics

- `connector_router_requests_total{method,action,outcome}` and `connector_router_request_duration_seconds{method,action,outcome}`.
- `connector_router_ready_backends`: workers that can take a call.
- `connector_router_backend_calls_total{worker}` and `connector_router_backend_in_flight{worker}`.
- `connector_router_response_bytes{method}`.
- `connector_router_retries_total{reason}`: attempts after the first, by the outcome of the attempt before (`bounced_*` or `possibly_applied`).
- `connector_router_auth_failures_total{reason}`: calls refused with `UNAUTHENTICATED`, by check (`missing_token`, `bad_signature`, `expired`, `body_mismatch` and so on).
- `connector_router_cap_rejections_total`: calls refused at a team cap. It has no team label, to keep the series count fixed. The log line names the team.
- The registry metrics from `common-worker-routing`, with the prefix `connector_router`.
- `grpc_server_*` from `common-grpc`.

## Tests

`cargo test -p connector-gateway-router` runs the unit tests and the tests that drive the router against fake Rust Flight workers: `tests/router.rs`, `tests/retries.rs` and `tests/gate.rs`.

`tests/pyarrow.rs` drives the router against a real pyarrow Flight server (`tests/pyarrow_worker.py`). It is ignored by default:

```sh
PYARROW_PYTHON=/path/to/python-with-pyarrow cargo test -p connector-gateway-router --test pyarrow -- --ignored
```
