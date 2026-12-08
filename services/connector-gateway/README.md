# Connector gateway worker

The connector gateway runs the calls that connect to a customer's data source or destination, outside the web process.
The web process resolves the source config and sends it with each call, so the gateway needs no database.
This gives the web process least privilege: it no longer opens connections to customer hosts.

```text
web (Django) -> connector-gateway-router -> worker pod: Flight server -> dispatcher -> action handler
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

A busy or draining worker (checks 2 and 8) does not return a response.
It fails the call with gRPC `UNAVAILABLE` (`FlightUnavailableError`) and the status details `connector-gateway-refused:busy` or `connector-gateway-refused:draining`.
The router retries a call on another worker only when it reads one of these markers, for every action.
Any other failure before the handler runs returns a `TransportError` with `retry_safe: true`.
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

## Layout

| Path                                    | What it holds                                                                       |
| --------------------------------------- | ----------------------------------------------------------------------------------- |
| `worker/server.py`                      | The Flight server and `main()`                                                      |
| `worker/actions/__init__.py`            | The handler registry (`REGISTRY`), the `Deadline` and `ClassifiedSourceError` types |
| `worker/dispatch.py`                    | The `Dispatcher` interface and `InlineDispatcher`                                   |
| `worker/probes.py`                      | The HTTP server for `/_liveness`, `/_readiness` and `/metrics`                      |
| `worker/state.py`                       | Readiness, draining and the call slots                                              |
| `worker/settings.py`                    | The worker's runtime config, read from the environment                              |
| `worker/metrics.py`                     | The Prometheus metrics                                                              |
| `posthog/settings/connector_gateway.py` | The Django settings, used where a handler needs Django                              |

The Flight process stays light: it does not set up Django or import sources.
`InlineDispatcher` runs handlers in the Flight process, for tests and local runs.
`main()` uses it with the empty registry until the forkserver dispatcher replaces it.

## Run it locally

### With `hogli start`

Turn on the `connector_gateway` intent with `hogli dev:setup`, then run `hogli start`.
The intent is off by default.
It starts two processes, `connector-gateway-worker` and `connector-gateway-router`, and gives the `backend` process the router's address.
The first start builds the router with cargo, so it takes a few minutes.
The worker needs no database.

| Process                    | Port   | Serves                                                             |
| -------------------------- | ------ | ------------------------------------------------------------------ |
| `connector-gateway-router` | `8815` | Flight. This is `CONNECTOR_GATEWAY_URL` (`grpc://127.0.0.1:8815`). |
| `connector-gateway-router` | `9112` | `/_readiness`, `/_liveness`, `/metrics`                            |
| `connector-gateway-worker` | `8816` | Flight. Only the router calls it.                                  |
| `connector-gateway-worker` | `8094` | `/_liveness`, `/_readiness`, `/metrics`                            |

These ports differ from the defaults because `8001` is the port of the Django metrics exporter.
All the ports are on `127.0.0.1`, and `bin/connector-gateway-dev-env` lists them.

The router, the worker and web must hold the same token key.
In local development the key is `local-dev-connector-gateway-jwt-secret`.
Only the dev config sets it: `bin/connector-gateway-dev-env` holds it, the two gateway processes source it, and the `backend` process sources it when the intent is on.
No Python or Rust code has a default key, so a deployed service refuses to start without `CONNECTOR_GATEWAY_JWT_SECRETS`.
To use another key, export `CONNECTOR_GATEWAY_JWT_SECRETS` before `hogli start`. Use at least 32 bytes.

Local runs use plaintext gRPC, as the default deployment does, and keep the token check on.
The dev config never sets `CONNECTOR_GATEWAY_INSECURE_DEV`.
The router also gets `ROUTER_REPLICAS=1` and `TEAM_CONCURRENCY_CAP=60`, so one team may have 60 calls in flight.
To try TLS, export the TLS variables of the worker and the router before `hogli start`, for example `CONNECTOR_GATEWAY_TLS_CERT_FILE` and `GRPC_TLS_CERT_PATH`.
The dev config passes them through.

The `backend` process also gets `CONNECTOR_GATEWAY_URL` and the key as plain environment variables.
Nothing in web reads them yet, because the Django setting and the caller that uses them come in a later PR.
Until then only the router and the worker use the key.
Developers who do not turn the intent on get none of this.

### Smoke test

With both processes running, check that they are ready, then send a signed `source.validate` call through the router:

```bash
curl localhost:9112/_readiness
curl localhost:8094/_readiness
PYTHONPATH=. python services/connector-gateway/smoke.py
```

The router forwards only the actions of the contract, so `health` is not a call through the router.
The router checks the worker with its `/_readiness` endpoint instead.

The script reads `CONNECTOR_GATEWAY_URL` and `CONNECTOR_GATEWAY_JWT_SECRETS` (the dev values when they are unset).
It mints a token for the call and prints the worker's answer.
Until the worker has a handler for `source.validate`, the answer is a decoded error, and the script still exits 0.
A token that fails the router's checks gets `UNAUTHENTICATED`, and a router with no worker gets `UNAVAILABLE`.

### The worker alone

From the repo root:

```bash
CONNECTOR_GATEWAY_JWT_SECRETS=local-dev-connector-gateway-jwt-secret \
PYTHONPATH=.:services/connector-gateway \
python -m worker.server
```

Check it:

```bash
curl localhost:8001/_readiness
python -c "from pyarrow import flight; print(list(flight.FlightClient('grpc://127.0.0.1:8815').do_action(flight.Action('health', b'')))[0].body.to_pybytes())"
```

## Environment variables

| Variable                               | Default   | What it sets                                                                  |
| -------------------------------------- | --------- | ----------------------------------------------------------------------------- |
| `CONNECTOR_GATEWAY_JWT_SECRETS`        | none      | Token verification keys, comma-separated, newest first. Required.             |
| `CONNECTOR_GATEWAY_FLIGHT_HOST`        | `0.0.0.0` | The Flight server's bind address                                              |
| `CONNECTOR_GATEWAY_FLIGHT_PORT`        | `8815`    | The Flight server's port                                                      |
| `CONNECTOR_GATEWAY_HTTP_HOST`          | `0.0.0.0` | The probe server's bind address                                               |
| `CONNECTOR_GATEWAY_HTTP_PORT`          | `8001`    | The probe server's port                                                       |
| `CONNECTOR_GATEWAY_CAPACITY`           | `4`       | Calls that run at the same time. A call over the limit gets `busy`.           |
| `CONNECTOR_GATEWAY_DRAIN_SECONDS`      | `115`     | How long the worker waits for calls in flight after SIGTERM. A finite number. |
| `CONNECTOR_GATEWAY_TLS_CERT_FILE`      | none      | The listener's PEM certificate chain. Optional: unset serves plaintext gRPC.  |
| `CONNECTOR_GATEWAY_TLS_KEY_FILE`       | none      | The listener's PEM private key. Set together with the certificate.            |
| `CONNECTOR_GATEWAY_TLS_CLIENT_CA_FILE` | none      | When set, require a client certificate signed by this CA.                     |
| `CONNECTOR_GATEWAY_INSECURE_DEV`       | off       | A local-run flag. Off in every deployment. Refused unless `DEBUG` is on.      |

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
