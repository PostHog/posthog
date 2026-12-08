# connector-gateway-router

An Arrow Flight router in front of the connector-gateway worker pods.
Callers send `DoAction` and `ListActions` to the router's Service.
The router picks a worker pod for each call and passes the call through.
It reads only headers, never the request body.

Every other Flight method answers `UNIMPLEMENTED`.

## Startup

The router refuses to start without a call gate that checks callers.
`CONNECTOR_GATEWAY_INSECURE_DEV=1` lifts that, for local development only; it stays 0 in every deployment.
The router has no gate that checks callers yet, so today it starts only with that flag.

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
2. The `CallGate` admits or refuses the call (`src/gate.rs`).
3. The router sets the deadline (`src/deadline.rs`).
   The budget is `grpc-timeout`, then `x-connector-deadline-ms`, then `DEFAULT_DEADLINE_MS`, capped at `MAX_DEADLINE_MS`.
   The router keeps back `DEADLINE_MARGIN_MS`, so its `DEADLINE_EXCEEDED` reaches the caller before the caller's own timer fires.
4. One attempt (`src/attempt.rs`):
   - Pick a worker by weighted power-of-two-choices on in-flight calls per slot (`WORKER_SLOTS`).
   - Send the call with the allowlisted headers (`authorization`, `x-connector-action`, `x-connector-idempotent`, `x-request-id`).
     The router sends the time that is left both as `grpc-timeout` and as `x-connector-deadline-ms`, because a pyarrow Flight server cannot read `grpc-timeout`.
   - Wait for the first item of the response stream.
     The router replies to the caller only after that, so a retry can still send the call to another worker.
5. The router relays the rest of the stream.
   It applies the deadline to each item and stops above `MAX_RESPONSE_BYTES` (16 MiB) with `RESOURCE_EXHAUSTED`.
   At the deadline it also drops the results it queued for a caller that stopped reading.

An attempt ends in one of four outcomes:

| Outcome            | Meaning                                                                         | Caller sees                                                           |
| ------------------ | ------------------------------------------------------------------------------- | --------------------------------------------------------------------- |
| `Delivered`        | The worker answered with a stream.                                              | The stream.                                                           |
| `Refused`          | The worker answered with an error status.                                       | The worker's code and message.                                        |
| `Bounced`          | No worker started the call: no worker, connect failed, HTTP/2 stream refused, or the worker refused it. | `UNAVAILABLE`, `RESOURCE_EXHAUSTED` or `DEADLINE_EXCEEDED`, with `x-connector-attempt: bounced`. |
| `PossiblyApplied`  | The call was sent, and then the connection broke, the deadline passed, the response went above the limit, or the worker answered an unmarked `UNAVAILABLE`. | `UNAVAILABLE`, `DEADLINE_EXCEEDED` or `RESOURCE_EXHAUSTED`, with `x-connector-attempt: possibly_applied`. |

A worker refuses a call before it starts it with the code `UNAVAILABLE` (or `RESOURCE_EXHAUSTED`) and the status details `connector-gateway-refused:busy` or `connector-gateway-refused:draining`.
A pyarrow worker raises `FlightUnavailableError(message, b"connector-gateway-refused:busy")`: pyarrow sends `extra_info` as the status details.
Without the marker, the router cannot tell a refusal from a failure after the worker started, so the call counts as possibly applied.

The router makes one attempt per call.
`ConnectorRouter::forward` in `src/service.rs` is the only place that may send a call twice.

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
| `DEFAULT_DEADLINE_MS`             | `30000`                    | Budget of a call without a deadline header.                         |
| `MAX_DEADLINE_MS`                 | `110000`                   | Largest budget the router accepts: the contract's longest hard cap. At most the drain timeout and the graceful shutdown. |
| `DEADLINE_MARGIN_MS`              | `50`                       | Time kept back from the caller's budget.                            |
| `MAX_REQUEST_BYTES`               | `1048576`                  | Request body limit.                                                 |
| `MAX_RESPONSE_BYTES`              | `16777216`                 | Response limit, summed over the stream.                             |
| `GRPC_MAX_CONNECTION_AGE_SECS`    | `300`                      | Close caller connections after this long, so callers rebalance.     |
| `GRPC_KEEPALIVE_INTERVAL_SECS`    | `30`                       | HTTP/2 keepalive to callers, 0 to turn it off.                      |
| `GRPC_KEEPALIVE_TIMEOUT_SECS`     | `10`                       |                                                                     |
| `GRPC_GRACEFUL_SHUTDOWN_SECS`     | `115`                      | Time calls in flight get after shutdown starts.                     |
| `GLOBAL_SHUTDOWN_TIMEOUT_SECS`    | `125`                      | Bound on the whole shutdown. Keep it below the pod's grace period.  |
| `GRPC_TLS_CERT_PATH`              | empty                      | PEM certificate chain of the Flight server. With the key, the listener serves TLS. |
| `GRPC_TLS_KEY_PATH`               | empty                      | PEM private key of the Flight server.                               |
| `WORKER_TLS_CA_PATH`              | empty                      | PEM CA bundle that signs the worker certificates. With the server name, the router dials workers over TLS. |
| `WORKER_TLS_SERVER_NAME`          | empty                      | Name every worker certificate must carry.                           |
| `CONNECTOR_GATEWAY_INSECURE_DEV`  | `0`                        | `1` starts without a gate that checks callers. Local development only. No effect on TLS. |

In EndpointSlice mode the pod's service account needs `get`, `list` and `watch` on `endpointslices` (`discovery.k8s.io`) in the worker namespace.

## Metrics

- `connector_router_requests_total{method,action,outcome}` and `connector_router_request_duration_seconds{method,action,outcome}`.
  `action` is one of the contract's actions or `health`, else `unknown` (`KNOWN_ACTIONS` in `src/metrics.rs`).
- `connector_router_ready_backends`: workers that can take a call.
- `connector_router_transport_tls{side}`: 1 when the listener or the upstream side uses TLS, 0 for plaintext.
- `connector_router_backend_calls_total{worker}` and `connector_router_backend_in_flight{worker}`.
- `connector_router_response_bytes{method}`.
- The registry metrics from `common-worker-routing`, with the prefix `connector_router`.
- `grpc_server_*` from `common-grpc`. The router removes `x-client-name` and maps any path that is not a Flight method to one `unknown` path first, so callers cannot add series.

## Tests

`cargo test -p connector-gateway-router` runs the unit tests, `tests/router.rs` and `tests/tls.rs`, which drive the router against fake Rust Flight workers.
The TLS tests make a throwaway CA at run time.

`tests/pyarrow.rs` drives the router against a real pyarrow Flight server (`tests/pyarrow_worker.py`). It is ignored by default:

```sh
PYARROW_PYTHON=/path/to/python-with-pyarrow cargo test -p connector-gateway-router --test pyarrow -- --ignored
```
