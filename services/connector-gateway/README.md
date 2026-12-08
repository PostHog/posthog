# Connector gateway worker

The connector gateway runs the calls that connect to a customer's data source or destination, outside the web process.
The web process resolves the source config and sends it with each call, so the gateway needs no database.
This gives the web process least privilege: it no longer opens connections to customer hosts.

```text
web (Django) -> connector-gateway-router -> worker pod: Flight process -> forkserver -> one child process per call
```

This directory holds the worker.
The worker has no database, Redis, Kafka, ClickHouse or Temporal access, and it does not use the ORM.

## How a call works

Each call is an Arrow Flight `DoAction`:

- The action type is a `ConnectorAction` value, for example `source.validate`.
- The body is an encoded `ActionRequest` (JSON, at most 1 MiB), with the typed args model of the action.
- The one result is an encoded `ActionResponse` (JSON, at most 16 MiB), with the typed result model of the action or an error.

The contract is the package `products/warehouse_sources/backend/connector_gateway/contract/`. `table.py` holds `ACTIONS`.
The worker imports it only through `products/warehouse_sources/backend/facade/connector_gateway.py`.

The worker checks each call in this order:

1. The body size. pyarrow does not expose gRPC's receive size limit, and Arrow sets it to unlimited, so gRPC has already buffered the message at this point. The router enforces `MAX_REQUEST_BYTES` before it forwards a call, and the deployment must let only the router reach the Flight port.
2. The worker is not draining.
3. The `authorization: Bearer <token>` header holds a valid scoped service token, and the token's body hash matches the body.
4. The body decodes with the contract: size, then version, then action, then the action's models.
5. The token's team, action and request id match the body.
6. The action type matches the body, and `check_routing_headers` accepts the `x-connector-action`, `x-request-id` and `x-connector-idempotent` headers.
7. A handler exists for the action.
8. A call slot is free, and the worker did not start draining. The slot is held until the response is encoded.
9. The deadline has not passed when the handler would start.

Then a forkserver runs the call in a new child process (see [Process layout](#process-layout)).

A call that no process started fails with gRPC `UNAVAILABLE`, the message `<kind>: <message>` and the status details `connector-gateway-refused:<kind>` (pyarrow sends `extra_info` as `grpc-status-details-bin`).
The router retries a call on another worker only when the status details carry that marker. It counts a plain `UNAVAILABLE` as possibly applied.
That covers `busy` (no free call slot, or a forkserver at its child limit), `draining`, and `internal` for a forkserver that cannot start a child or that the worker cannot reach.
pyarrow has no error for `RESOURCE_EXHAUSTED`, so the marker, not the status code alone, tells the router that no work started.
Any other failure before the handler runs returns a `TransportError` with `retry_safe: true`.
A child that goes over a limit, crashes or runs past the deadline returns the `TransportError` kinds in [Limits](#limits).
A handler returns the action's result model. Its failures map like this:

- `ClassifiedSourceError(SourceError)`: the `SourceError` it holds.
- `TokenRefreshRequired`: a `TokenRefreshError`, so Django refreshes the token and sends the call again.
- Any other exception: a `SourceError` with code `unexpected`, the exception type and a fixed message, because the exception text can hold config values.
- A result model of another action, or a response over 16 MiB: a `TransportError` of kind `internal`.
  The worker never logs a request body, a response body or a config value.

### Deadline

pyarrow cannot read the gRPC deadline, so the router sends the remaining budget in the `x-connector-deadline-ms` header.
The worker uses the smallest of that budget, the request's `deadline_seconds` and the action's hard cap (`max_timeout_seconds`).
The action's `timeout_seconds` is only the default deadline that Django sends.
Without the header, it uses the smaller of the last two.

### Authentication

Django mints the token with `ScopedServiceJwtPurpose` (`connector_gateway/minting.py`).
The audience is `posthog:connector_gateway`, the time to live is 60 seconds, and the claims are `team_id`, `action`, `request_id` and `body_sha256`.
The Flight process does not run `django.setup()`, so it verifies with PyJWT in `connector_gateway/token.py`, with the same algorithm and audience.
It reads the keys from the `CONNECTOR_GATEWAY_JWT_SECRETS` environment variable, which comes from a Kubernetes secret.
Django reads the same variable into the `CONNECTOR_GATEWAY_JWT_SECRETS` setting. When it is empty, minting a token raises `ConnectorGatewayNotConfigured`.

### Transport

The default deployment serves plaintext gRPC inside the cluster.
In-cluster TLS is deferred to an infra-wide review.
Until then, two controls protect the hop:

- Network policies let only the router pods reach the worker, and only web-django reach the router.
- Every call carries a signed, short-lived token for that one request, which the router and the worker both check.

TLS is optional and needs only config:

- Set `CONNECTOR_GATEWAY_TLS_CERT_FILE` and `CONNECTOR_GATEWAY_TLS_KEY_FILE` to serve TLS.
- Set `CONNECTOR_GATEWAY_TLS_CLIENT_CA_FILE` as well to require a client certificate signed by that CA (mutual TLS).
- A certificate without a key, a key without a certificate, or a client CA without both is a startup error.

The transport changes nothing else.
The worker refuses to start without `CONNECTOR_GATEWAY_JWT_SECRETS`, and every call goes through the same token, body and header checks and the same capacity limits.
The startup log line and the `connector_gateway_worker_transport_tls` gauge (1 for TLS, 0 for plaintext) show which transport the listener uses.

### Django settings

`posthog/settings/connector_gateway.py` gives handlers Django without store access.
Before the base settings load, it removes every environment variable that names a store (Redis, Kafka, ClickHouse, Postgres, Temporal, personhog), and it points the main ones at hosts that cannot resolve.
So a pod that inherits a shared environment still cannot reach those stores through settings.

## Process layout

```text
Flight process (gRPC threads, no Django)
  └─ forkserver process x CONNECTOR_GATEWAY_FORKSERVERS (one thread, Django and every source loaded)
       └─ one child process per call (resource limits, runs the handler, exits)
```

- The Flight process starts the forkservers with `python -m worker.isolation` and talks to them over a unix socket in a temporary directory.
  A message is a JSON header and a raw body, each sent as a 4-byte big-endian length and the bytes.
  Calls go to the forkservers in turn.
- A forkserver sets up Django with `posthog.settings.connector_gateway`, imports every source and the handler registry, and runs the warm-ups.
  Then it runs `gc.freeze()` and checks that `/proc/self/task` has exactly 1 thread.
  A fork copies only the calling thread, so a lock that another thread held stays locked in the child.
  It also applies the child limits once in a throwaway child.
  When a check fails, the forkserver exits and the worker does not start.
- One call:
  1. The Flight process sends a header: the action, the request id, the absolute deadline and the body size.
  2. The forkserver forks a child, or answers `draining`, `busy` (at `CONNECTOR_GATEWAY_CAPACITY` children), `expired` or `fork_failed`.
  3. The child closes the forkserver's sockets and pipes, applies the limits below and sends `forked`.
     The Flight process then sends the request body, which only the child reads.
  4. The child runs the handler, sends `exit` with the response and exits with `os._exit`.
- The forkserver reads only call headers.
  Request bodies and responses go between the Flight process and the child, so the forkserver's memory, which every later child copies, never holds another call's data.
- The forkserver kills the child (`SIGKILL` to its process group) at the deadline, or when the Flight process half-closes the socket because the caller cancelled.
  It answers `exit` for a child that stopped without a response when it reaps the child, so a call keeps its slot until its child is gone.
  A status pipe from the child tells the forkserver that the child is not in the middle of a message.
  After each reap it kills any orphan, a descendant that left the child's process group.
- The deadline is a `time.monotonic()` value from the Flight process. CLOCK_MONOTONIC is the same clock in every process on the machine, so the deadline never restarts.
- Both ends check the peer's pid with `SO_PEERCRED`.
  The forkserver takes calls only from the Flight process, and the Flight process sends a call only to the forkserver it started.
  A child runs as the same user and could otherwise connect to the socket, or put its own socket at the path.
- The forkserver gets no `CONNECTOR_GATEWAY_*` variable, the token keys and the TLS file paths among them.
  A child runs as the same user, so it can still read a TLS key file that the pod mounts. Phase 1 serves plaintext gRPC inside the cluster.
  The Flight process and the forkserver are not dumpable (`PR_SET_DUMPABLE` 0), and a child keeps that, so another process of the same user cannot read their memory or environment, and no core dump holds call data.
- A child's log lines go to the pod log, as in the web process, with the call's `request_id` and `connector_action` bound.
  A child exits with `os._exit`, so it cannot report to error tracking. It returns the error in the response: a `SourceError`, a `TokenRefreshError` or a `TransportError`.
- The Flight process stays light: it does not set up Django or import sources.
- With `CONNECTOR_GATEWAY_ISOLATION=inline`, `InlineDispatcher` runs handlers in the Flight process instead, for local runs on a machine without Linux.

### Keep the forkserver at one thread

Some libraries start threads when they are imported. The forkserver prevents each of them:

| Source of the thread                                 | Prevention                                                                   |
| ---------------------------------------------------- | ---------------------------------------------------------------------------- |
| OpenBLAS, the jemalloc builds in polars and pyarrow  | `OPENBLAS_NUM_THREADS=1`, `_RJEM_MALLOC_CONF` and `JE_ARROW_MALLOC_CONF`     |
| The Snowflake connector, the posthoganalytics client | `SNOWFLAKE_DISABLE_MINICORE=1`, `OPT_OUT_CAPTURE=1`                          |
| `import duckdb` (its default connection)             | Modules on the source import path import duckdb in the function that uses it |
| `import polars` (its spill cleanup thread)           | clickhouse_connect, the only importer, loads while polars is hidden          |

The forkserver sets the environment variables itself.
A new module-level import of duckdb or polars on the source import path stops the worker at startup.
The test `test_full_bootstrap_has_one_thread_and_children_cannot_use_the_orm` catches it in CI.

### Limits

| Limit                                                                                                | When the child goes over it                                                            | Error kind                                     |
| ---------------------------------------------------------------------------------------------------- | -------------------------------------------------------------------------------------- | ---------------------------------------------- |
| The call's deadline                                                                                  | The forkserver kills the child                                                         | `timeout`                                      |
| `RLIMIT_AS`: the forkserver's mapped size at the fork + `CONNECTOR_GATEWAY_CHILD_MEMORY_HEADROOM_MB` | An allocation raises `MemoryError`                                                     | `resource_limit`                               |
| `RLIMIT_CPU`: the deadline rounded up to whole seconds, + 1 (soft) and + 2 (hard)                    | `SIGXCPU`, then `SIGKILL`. Only work on several threads gets there before the deadline | `resource_limit`                               |
| The pod's memory limit                                                                               | The kernel's out-of-memory killer sends `SIGKILL`                                      | `resource_limit`                               |
| `RLIMIT_NOFILE`: `CONNECTOR_GATEWAY_CHILD_OPEN_FILES`                                                | Opening a file or socket fails, and the handler sees the error                         | the handler's (`unexpected` when unclassified) |
| `RLIMIT_CORE` 0, `PR_SET_NO_NEW_PRIVS`, `PR_SET_PDEATHSIG`                                           | No core files, no privileges from setuid binaries, the child dies with the forkserver  | none                                           |

Another signal, an exit without a response, or a response that does not decode returns `child_crashed`.
A limit above the hard limit that the pod already has is lowered to it.
A call whose caller went away gets `timeout` with the message "the caller cancelled the call", and the metrics record it as `cancelled`.

`CONNECTOR_GATEWAY_CAPACITY` limits the calls in flight, so it also limits the children in flight.
The pod's memory limit must hold the Flight process, each forkserver and `CONNECTOR_GATEWAY_CAPACITY` children at their peak: the per-child limits do not protect the other processes in the pod.

### Draining

1. SIGTERM reaches the Flight process. `tini` forwards it.
2. `/_readiness` returns 503, and new calls fail with gRPC `UNAVAILABLE` and `connector-gateway-refused:draining`.
3. The calls in flight finish, or the forkserver kills them at their deadline. The worker waits up to `CONNECTOR_GATEWAY_DRAIN_SECONDS`.
4. The Flight process sends SIGTERM to each forkserver. A forkserver stops taking calls, waits for its children, and exits.
5. The Flight process exits with 0.

After the drain, the forkservers and the Flight server get up to 5 seconds each to stop, 10 seconds in total.
Set `terminationGracePeriodSeconds` to at least `CONNECTOR_GATEWAY_DRAIN_SECONDS` + 10 seconds (125 with the default), so that Kubernetes does not kill a draining pod.
When a forkserver dies, the worker drains and exits with 1, so Kubernetes restarts the container.

## Layout

| Path                                    | What it holds                                                                       |
| --------------------------------------- | ----------------------------------------------------------------------------------- |
| `worker/server.py`                      | The Flight server and `main()`                                                      |
| `worker/actions/__init__.py`            | The handler registry (`REGISTRY`), the `Deadline` and `ClassifiedSourceError` types |
| `worker/dispatch.py`                    | The `Dispatcher` interface, `ForkserverDispatcher` and `InlineDispatcher`           |
| `worker/isolation.py`                   | The forkserver process, the child setup and `ForkserverProcess`                     |
| `worker/framing.py`                     | The messages between the Flight process, the forkserver and the children            |
| `worker/probes.py`                      | The HTTP server for `/_liveness`, `/_readiness` and `/metrics`                      |
| `worker/state.py`                       | Readiness, draining and the call slots                                              |
| `worker/settings.py`                    | The worker's runtime config, read from the environment                              |
| `worker/metrics.py`                     | The Prometheus metrics                                                              |
| `posthog/settings/connector_gateway.py` | The Django settings, used where a handler needs Django                              |

## Run it locally

From the repo root:

```bash
CONNECTOR_GATEWAY_JWT_SECRETS=local-dev-connector-gateway-jwt \
PYTHONPATH=.:services/connector-gateway \
python -m worker.server
```

The worker needs Linux for the forkserver. On macOS, add `CONNECTOR_GATEWAY_ISOLATION=inline`.

Check it:

```bash
curl localhost:8001/_readiness
python -c "from pyarrow import flight; print(list(flight.FlightClient('grpc://127.0.0.1:8815').do_action(flight.Action('health', b'')))[0].body.to_pybytes())"
```

## Environment variables

| Variable                                     | Default         | What it sets                                                                                                               |
| -------------------------------------------- | --------------- | -------------------------------------------------------------------------------------------------------------------------- |
| `CONNECTOR_GATEWAY_JWT_SECRETS`              | none            | Token verification keys, comma-separated, newest first. Required.                                                          |
| `CONNECTOR_GATEWAY_FLIGHT_HOST`              | `0.0.0.0`       | The Flight server's bind address                                                                                           |
| `CONNECTOR_GATEWAY_FLIGHT_PORT`              | `8815`          | The Flight server's port                                                                                                   |
| `CONNECTOR_GATEWAY_HTTP_HOST`                | `0.0.0.0`       | The probe server's bind address                                                                                            |
| `CONNECTOR_GATEWAY_HTTP_PORT`                | `8001`          | The probe server's port                                                                                                    |
| `CONNECTOR_GATEWAY_CAPACITY`                 | `4`             | Calls that run at the same time. A call over the limit fails with gRPC `UNAVAILABLE` and `connector-gateway-refused:busy`. |
| `CONNECTOR_GATEWAY_DRAIN_SECONDS`            | `115`           | How long the worker waits for calls in flight after SIGTERM. The default is the longest action hard cap + 5 seconds.       |
| `CONNECTOR_GATEWAY_TLS_CERT_FILE`            | none            | The listener's PEM certificate chain. With the key, the listener serves TLS. Without both, it serves plaintext gRPC.       |
| `CONNECTOR_GATEWAY_TLS_KEY_FILE`             | none            | The listener's PEM private key. Required with the certificate.                                                             |
| `CONNECTOR_GATEWAY_TLS_CLIENT_CA_FILE`       | none            | When set, require a client certificate signed by this CA.                                                                  |
| `CONNECTOR_GATEWAY_INSECURE_DEV`             | off             | A local-run flag. Off in every deployment. Refused unless `DEBUG` is on.                                                   |
| `CONNECTOR_GATEWAY_ISOLATION`                | `forkserver`    | `forkserver` runs each call in a child process. `inline` runs it in the Flight process.                                    |
| `CONNECTOR_GATEWAY_FORKSERVERS`              | `1`             | Forkserver processes. Each one loads Django and every source.                                                              |
| `CONNECTOR_GATEWAY_LOAD_SOURCES`             | `true`          | Set up Django and import every source before the first call. Tests turn it off.                                            |
| `CONNECTOR_GATEWAY_WARMUPS`                  | `http,postgres` | Warm-ups that run in the forkserver before the first fork. Empty turns them off.                                           |
| `CONNECTOR_GATEWAY_CHILD_MEMORY_HEADROOM_MB` | `1024`          | Virtual memory a child can map above the forkserver's mapped size                                                          |
| `CONNECTOR_GATEWAY_CHILD_OPEN_FILES`         | `256`           | `RLIMIT_NOFILE` of a child                                                                                                 |

The forkserver needs a writable temporary directory (`TMPDIR`, `/tmp` by default) for its sockets.

## Ports

| Port   | Protocol                                                 | Serves                                                                      |
| ------ | -------------------------------------------------------- | --------------------------------------------------------------------------- |
| `8815` | Arrow Flight (plaintext by default, TLS when configured) | Connector calls and the `health` action                                     |
| `8001` | HTTP                                                     | `/_liveness`, `/_readiness` (503 at startup and while draining), `/metrics` |

## Metrics

- `connector_gateway_action_total{action,source_type,outcome}`: calls. `outcome` is `ok`, a `TransportErrorKind`, `source_error` or `token_refresh`.
- `connector_gateway_action_duration_seconds{action,outcome}`: call duration.
- `connector_gateway_in_flight`: calls that run now.
- `connector_gateway_capacity`: calls that can run at the same time.
- `connector_gateway_busy_total`: calls refused because every slot was in use.
- `connector_gateway_child_exit_total{reason}`: child processes by how they ended: `ok`, `timeout`, `child_crashed`, `resource_limit` or `cancelled`. `ok` means the child sent a response, which can hold an error.
- `connector_gateway_fork_duration_seconds`: the time from the fork to the child being ready for the request body.
- `connector_gateway_children_in_flight`: child processes that run a call now.
- `connector_gateway_worker_transport_tls`: 1 when the Flight listener serves TLS, 0 for plaintext.

## Image

`Dockerfile` builds FROM the main PostHog image of the same commit, because the worker runs the source classes of that image.
It runs as the non-root `posthog` user under `tini`, with this directory as the build context.

## Tests

```bash
pytest services/connector-gateway/worker/tests
```

The `Run connector gateway worker tests` step of `.github/workflows/ci-python.yml` runs them when this directory or the modules it imports change.
The tests of the contract, the token and the Django settings are in `products/warehouse_sources/backend/connector_gateway/tests/` and run in the product's backend shard.

The isolation tests need Linux. One of them loads Django and every source in a forkserver, so it takes about 20 seconds.
