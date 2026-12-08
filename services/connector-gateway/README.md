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
| `worker/actions/source.py`              | The handler of the `source.*` actions                                               |
| `worker/dispatch.py`                    | The `Dispatcher` interface and `InlineDispatcher`                                   |
| `worker/probes.py`                      | The HTTP server for `/_liveness`, `/_readiness` and `/metrics`                      |
| `worker/state.py`                       | Readiness, draining and the call slots                                              |
| `worker/settings.py`                    | The worker's runtime config, read from the environment                              |
| `worker/metrics.py`                     | The Prometheus metrics                                                              |
| `posthog/settings/connector_gateway.py` | The Django settings, used where a handler needs Django                              |

The Flight process stays light: it does not set up Django or import sources.
`InlineDispatcher` runs handlers in the Flight process, for tests and local runs.
`main()` uses it with the empty registry until the forkserver dispatcher replaces it.

## Source actions

`worker/actions/source.py` registers one handler for the seven `source.*` actions.
It calls `run_source_action` in `products/warehouse_sources/backend/connector_gateway/source_actions.py`, which rebuilds the source from the request, runs one method of it and answers with the result model of the action (`contract/actions/source.py`).

| Action                            | Source method                                                                            | Result model                                             |
| --------------------------------- | ---------------------------------------------------------------------------------------- | -------------------------------------------------------- |
| `source.validate`                 | `validate_credentials`, or `validate_credentials_for_access_method` with `access_method` | `ValidateResult` (`valid`, `message`, `unreachable`)     |
| `source.discover_schemas`         | `get_schemas`                                                                            | `DiscoverSchemasResult`                                  |
| `source.describe_schema`          | `describe_pinned_schema`                                                                 | `DescribeSchemaResult`                                   |
| `source.get_endpoint_permissions` | `get_endpoint_permissions`                                                               | `EndpointPermissionsResult`                              |
| `source.get_connection_metadata`  | `get_connection_metadata`, or none                                                       | `ConnectionMetadataResult` (`metadata` is null for none) |
| `source.list_accounts`            | `get_oauth_accounts` (`kind=oauth`), `get_credential_accounts` (`kind=credential`)       | `ListAccountsResult`                                     |
| `source.preview_resource`         | `preview_resource`                                                                       | `PreviewResourceResult`                                  |

The config is `request.config.job_inputs`, parsed with `source.parse_config`, so the web process sends `source.serialize_config(config)`.
Every call gets its `api_version` from `request.config.api_version`.
`source.list_accounts` with `kind=oauth` parses no config, and its `integration_id` must be one of `request.config.integrations`.
`connector_gateway/source_models.py` converts what a source returns to the result models, and back for the web process.

A call runs one source method at a time in each process, because the integration rows and the team facts are process globals.
A Custom source with OAuth2 secrets or an integration id is refused for `source.validate` and `source.preview_resource`, which need its database row.
A Custom preview that does not fit in a response comes back with an `error` text.
GitHub account listing reads the repository cache in the database, so it stays in the web process.

### Errors

The worker classifies a failure, so the web process never matches on driver text (`connector_gateway/classification.py`).
`user_message` and `http_status` are what the web views show for the same failure today, and the raw exception text is only in `detail`.

| Action                                                                                              | Failure                                                 | Code                                                                                                                                                                                                                                                    |
| --------------------------------------------------------------------------------------------------- | ------------------------------------------------------- | ------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| `source.validate`                                                                                   | Any exception                                           | `invalid_credentials`, or `unsupported_credential_character` for a `UnicodeEncodeError`                                                                                                                                                                 |
| `source.discover_schemas`, `describe_schema`, `get_endpoint_permissions`, `get_connection_metadata` | `NotImplementedError`                                   | `source_unavailable`                                                                                                                                                                                                                                    |
| The same four                                                                                       | The message of `classify_refresh_schemas_error`         | `connection_timeout`, `connection_failed`, `host_resolution_failed`, `host_unreachable`, `invalid_credentials`, `permission_denied`, `ssl_required`, `ssh_tunnel_failed`, `host_not_allowed`, `temporary_host_resolution`, or `schema_discovery_failed` |
| `source.list_accounts`                                                                              | `NotImplementedError`, `IntegrationAccountListingError` | `not_supported`, `account_listing_failed`                                                                                                                                                                                                               |
| `source.preview_resource`                                                                           | `NotImplementedError`, `ValueError`                     | `not_supported`, `invalid_input`                                                                                                                                                                                                                        |
| Any                                                                                                 | A config that does not parse, an unknown type           | `invalid_input`                                                                                                                                                                                                                                         |

A token refresh that a connector asks for is a `TokenRefreshError`, also when the source catches the exception.
Any other exception, and any call that needs a store the worker lacks, is `unexpected`.

`source.list_accounts` with `kind` `oauth` reads only the integration, so the request carries no source config (`job_inputs` is `{}`) and one snapshot of the integration that `integration_id` names. The handler does not parse a config for it.

## Calls from Django

`get_executor(team_id)` in `connector_gateway/executor.py` picks the executor once for each HTTP request:

- `RemoteExecutor` (`connector_gateway/remote_executor.py`) when the Django settings `CONNECTOR_GATEWAY_URL` (a plaintext `grpc://` URL) and `CONNECTOR_GATEWAY_JWT_SECRETS` are both set and the `connector-gateway-web` flag is on for the team (organization and project groups, local evaluation only).
- `LocalExecutor` in every other case: a self-hosted deployment, one setting without the other, a URL that is not `grpc://` (both with a warning), the flag off, or a flag check that raised.

With `RemoteExecutor`, a call whose action is not idempotent in `ACTIONS` runs in process unless `connector-gateway-web-mutations` is also on.
Two other kinds of call always run in process, because the worker cannot serve them: a config whose `aws_auth` uses an IAM role (the source calls AWS STS, and the worker has no AWS role), and any call of a Custom source with OAuth2 credentials.
A gateway that is down, busy, draining, over a limit or out of time is an error for the user. The call never falls back to the web process.

Each executor method builds the typed args of its action from `contract/actions/`, and decodes the typed result back into the type that `LocalExecutor` returns.
`destination.run_test_step` sends the resolved destination config (`resolve_destination_test_config`), never an integration id.
`connector_gateway/client.py` keeps one plaintext Flight client for each process id, because Granian forks its workers after it loads the app. It ignores `HTTP(S)_PROXY`, because the router is an in-cluster service.
Each call gets a new token and the routing headers of `routing_headers`. The deadline header is the action's default timeout, and the gRPC deadline is the action's hard cap, both from `ACTIONS`.
Django sends a call again only after a `TokenRefreshError`: it refreshes the integration that the error names (`refresh_integrations`) and sends the call one more time. The router owns every other retry.

`exception_for` in `remote_executor.py` turns a `GatewayError` into the exception that the view handles:

| Error                                                                                                   | Raised in Django                                                                                                                                                                              |
| ------------------------------------------------------------------------------------------------------- | --------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| `SourceError`                                                                                           | The class in `exception_type` with the text of `detail`, when this process already imported it and the class takes the text as its message                                                    |
| `SourceError` whose class cannot be rebuilt                                                             | The class that the view handles for the code (`NotImplementedError`, `HostNotAllowedError`, `IntegrationAccountListingError`), or a `ConnectorGatewayError` subclass with the same class name |
| `TokenRefreshError`                                                                                     | One refresh and one more call. A second refusal raises `ConnectorGatewayError`                                                                                                                |
| `TransportError` `timeout`                                                                              | `ConnectorGatewayUnavailableError` with a timeout message                                                                                                                                     |
| `TransportError` `busy`, `draining`, `child_crashed`, `resource_limit`, `unauthenticated`, or no answer | `ConnectorGatewayUnavailableError` with an unavailable message                                                                                                                                |
| `TransportError` `bad_request` or `internal`                                                            | `ConnectorGatewayError` with the transport message                                                                                                                                            |

The view helpers show the message of a `ConnectorGatewayUnavailableError` to the user and report the error.

## Run it locally

From the repo root:

```bash
CONNECTOR_GATEWAY_JWT_SECRETS=local-dev-connector-gateway-jwt \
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
