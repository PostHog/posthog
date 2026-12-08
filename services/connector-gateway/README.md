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

- The action type is a `ConnectorAction` value, for example `source.validate_credentials`.
- The body is an encoded `ActionRequest` (JSON, at most 1 MiB).
- The one result is an encoded `ActionResponse` (JSON, at most 16 MiB).

The contract is `products/warehouse_sources/backend/connector_gateway/contract.py`.
The worker imports it only through `products/warehouse_sources/backend/facade/connector_gateway.py`.

The worker checks each call in this order:

1. The body size. pyarrow does not expose gRPC's receive size limit, and Arrow sets it to unlimited, so gRPC has already buffered the message at this point. The router enforces `MAX_REQUEST_BYTES` before it forwards a call, and the deployment must let only the router reach the Flight port.
2. The worker is not draining.
3. The `authorization: Bearer <token>` header holds a valid scoped service token, and the token's body hash matches the body.
4. The body decodes with the contract.
5. The token's team, action and request id match the body.
6. The action type, the `x-connector-action` header and the body name the same action. When the `x-request-id` header is present, it matches the body.
7. A handler exists for the action.
8. A call slot is free, and the worker did not start draining. The slot is held until the response is encoded.
9. The deadline has not passed when the handler would start.

A failure before the handler runs returns an error with `retry_safe: true`.
A failure in the handler returns `source_error` (the handler raised `ActionFailed`) or `internal` (any other exception), with `retry_safe: false`.
An `internal` error carries the exception type and a fixed message, because the exception text can hold config values.
The worker never logs a request body, a response body or a config value.

### Deadline

pyarrow cannot read the gRPC deadline, so the router sends the remaining budget in the `x-connector-deadline-ms` header.
The worker uses the smallest of that budget, the request's `deadline_seconds` and the action's `timeout_seconds`.
Without the header, it uses the smaller of the last two.

### Authentication

Django mints the token with `ScopedServiceJwtPurpose` (`connector_gateway/minting.py`).
The audience is `posthog:connector_gateway`, the time to live is 60 seconds, and the claims are `team_id`, `action`, `request_id` and `body_sha256`.
The Flight process does not run `django.setup()`, so it verifies with PyJWT in `connector_gateway/token.py`, with the same algorithm and audience.
It reads the keys from the `CONNECTOR_GATEWAY_JWT_SECRETS` environment variable, which comes from a Kubernetes secret.
Django reads the same variable into the `CONNECTOR_GATEWAY_JWT_SECRETS` setting. When it is empty, minting a token raises `ConnectorGatewayNotConfigured`.

### Transport

Calls carry resolved credentials, so the Flight listener serves TLS only.
Set `CONNECTOR_GATEWAY_TLS_CERT_FILE` and `CONNECTOR_GATEWAY_TLS_KEY_FILE` (cert-manager provides them in the deployment).
Set `CONNECTOR_GATEWAY_TLS_CLIENT_CA_FILE` as well to require a client certificate signed by that CA (mutual TLS).
Without TLS files, the worker does not start, unless `CONNECTOR_GATEWAY_INSECURE_DEV=1` and `DEBUG=1` are both set for a local run.

### Django settings

`posthog/settings/connector_gateway.py` gives handlers Django without store access.
Before the base settings load, it removes every environment variable that names a store (Redis, Kafka, ClickHouse, Postgres, Temporal, personhog), and it points the main ones at hosts that cannot resolve.
So a pod that inherits a shared environment still cannot reach those stores through settings.

## Layout

| Path                                    | What it holds                                                              |
| --------------------------------------- | -------------------------------------------------------------------------- |
| `worker/server.py`                      | The Flight server and `main()`                                             |
| `worker/actions/__init__.py`            | The handler registry (`REGISTRY`), the `Deadline` and `ActionFailed` types |
| `worker/actions/source.py`              | The handler of the `source.*` actions                                      |
| `worker/dispatch.py`                    | The `Dispatcher` interface and `InlineDispatcher`                          |
| `worker/probes.py`                      | The HTTP server for `/_liveness`, `/_readiness` and `/metrics`             |
| `worker/state.py`                       | Readiness, draining and the call slots                                     |
| `worker/settings.py`                    | The worker's runtime config, read from the environment                     |
| `worker/metrics.py`                     | The Prometheus metrics                                                     |
| `posthog/settings/connector_gateway.py` | The Django settings, used where a handler needs Django                     |

The Flight process stays light: it does not set up Django or import sources.
`InlineDispatcher` runs handlers in the Flight process, for tests and local runs.
`main()` uses it with the empty registry until the forkserver dispatcher replaces it.

## Source actions

`worker/actions/source.py` registers one handler for the nine `source.*` actions.
It calls `run_source_action` in `products/warehouse_sources/backend/connector_gateway/source_actions.py`, which rebuilds the source from the request, runs one method of it and encodes the result.
Each action reads these `args` (`connector_gateway/source_args.py`), which are the keyword arguments of the source method:

| Action                            | Args                                                                                       | Result                                                  |
| --------------------------------- | ------------------------------------------------------------------------------------------ | ------------------------------------------------------- |
| `source.validate_credentials`     | `schema_name`, `api_version`, `source_id`, `owner_user_id`, `access_method`, `require_ssl` | `{valid, message}`                                      |
| `source.get_schemas`              | `names`, `force_refresh`, `api_version`                                                    | list of schemas                                         |
| `source.describe_pinned_schema`   | `name`, `schema_metadata`                                                                  | a schema, or `null`                                     |
| `source.get_endpoint_permissions` | `endpoints`, `api_version`                                                                 | `{endpoint: reason or null}`                            |
| `source.get_connection_metadata`  | `require_ssl`                                                                              | an object, or `null`                                    |
| `source.host_checks`              | `host`, `using_ssh_tunnel`, `port`, `source_type`, `check_ssh_tunnel`                      | `{ssh_tunnel, host}`, each `{valid, message}` or `null` |
| `source.list_oauth_accounts`      | `integration_id`, `search`                                                                 | list of accounts                                        |
| `source.list_credential_accounts` | `api_version`                                                                              | list of accounts                                        |
| `source.preview_resource`         | `resource_name`, `max_rows`, `owner_user_id`                                               | `{rows, row_count, columns, error}`                     |

The config is `request.config.job_inputs`, parsed with `source.parse_config`, so the web process sends `source.serialize_config(config)`.
An absent `api_version` arg means the pin in `request.config.api_version`.
`access_method` runs `validate_credentials_for_access_method`, which only Postgres and MySQL have.
The decoders in `connector_gateway/codecs.py` turn each result back into the type that the source method returns.

A call runs one source method at a time in each process, because the integration rows and the team facts are process globals.
`source.list_oauth_accounts` parses no config, and `args.integration_id` must be one of `request.config.integrations`.
A Custom source with OAuth2 secrets or an integration id is refused for `source.validate_credentials` and `source.preview_resource`, which need its database row.
A result that does not fit in a response is reduced: a Custom preview that is too large comes back with an `error` text.
GitHub account listing reads the repository cache in the database, so it stays in the web process.

A failure keeps the class path of the exception in `exception_type` and its text in `message`.
`TokenRefreshRequired` (also when it wraps another exception) is `token_refresh_required`, a host guard rejection is `host_not_allowed`, and a call that reads the database is `internal`.
Other exceptions are `source_error`, and `expected` is true when the text matches `get_non_retryable_errors()`.

`source.list_oauth_accounts` reads only the integration, so the request carries no source config (`job_inputs` is `{}`) and one snapshot of the integration that `integration_id` names. The handler does not parse a config for it.

## Calls from Django

`get_executor(team_id)` in `connector_gateway/executor.py` picks the executor once for each HTTP request:

- `RemoteExecutor` (`connector_gateway/remote_executor.py`) when the Django settings `CONNECTOR_GATEWAY_URL` and `CONNECTOR_GATEWAY_JWT_SECRETS` are both set and the `connector-gateway-web` flag is on for the team (organization and project groups, local evaluation only).
- `LocalExecutor` in every other case: a self-hosted deployment, one setting without the other (a warning names the missing one), `CONNECTOR_GATEWAY_TLS_CA_FILE` with a `grpc://` URL (a warning too), the flag off, or a flag check that raised.

With `RemoteExecutor`, a call whose action is not idempotent runs in process unless `connector-gateway-web-mutations` is also on.
Two other kinds of call always run in process, because the worker cannot serve them: a config whose `aws_auth` uses an IAM role (the source calls AWS STS, and the worker has no AWS role), and `source.validate_credentials` or `source.preview_resource` for a Custom source with OAuth2 credentials.
A gateway that is down, busy, draining, over a limit or out of time is an error for the user. The call never falls back to the web process.

`connector_gateway/client.py` keeps one Flight client for each process id, because Granian forks its workers after it loads the app.
The URL scheme picks the channel. `grpc://` is plaintext gRPC, the default deployment inside the cluster. `grpc+tls://` is optional and needs only config: it verifies the router's certificate against the CA in the PEM file that `CONNECTOR_GATEWAY_TLS_CA_FILE` names, or against the system roots when that setting is empty. An unreadable CA file fails the call, and the client never falls back to the system roots. There is no certificate pinning. The client ignores `HTTP(S)_PROXY` in both modes, because the router is an in-cluster service. The `posthog_connector_gateway_client_tls` gauge and a log line on client creation say which mode a process uses.
Each call gets a new token and the headers `x-connector-action`, `x-connector-idempotent` (from `ACTIONS`), `x-request-id` and `x-connector-deadline-ms`, with a gRPC timeout of the action's timeout plus 5 seconds.
Django sends a call again only after `token_refresh_required`: it refreshes the integration that the message names (`refresh_integrations`) and sends the call one more time. The router owns every other retry.

### Args of the other actions

The `webhook.*`, `cdc.*` and `destination.*` handlers must read these `args` and encode their results with `connector_gateway/webhook_cdc_destination_codecs.py`.
For `webhook.*` and `cdc.*`, the source config is in `request.config.job_inputs` as for the `source.*` actions.
For `destination.*`, `request.config.source_type` is `destination:<type>` and `job_inputs` holds the destination config.

| Action                         | Args                                                                                                        | Result                                           |
| ------------------------------ | ----------------------------------------------------------------------------------------------------------- | ------------------------------------------------ |
| `webhook.get_info`             | `webhook_url`, `api_version`                                                                                | `ExternalWebhookInfo` or `null`                  |
| `webhook.create`               | `webhook_url`, `api_version`                                                                                | `{success, error, extra_inputs, pending_inputs}` |
| `webhook.sync_events`          | `webhook_url`, `eligible_schema_names`, `api_version`                                                       | `{success, error}`                               |
| `webhook.delete`               | `webhook_url`, `api_version`                                                                                | `{success, error}`                               |
| `webhook.inputs_updated`       | `webhook_url`, `inputs`, `api_version`                                                                      | `{valid, message}`                               |
| `cdc.check_prerequisites`      | `management_mode`, `tables`, `setup`, `require_ssl`, `source_id`, `schema`                                  | list of messages                                 |
| `cdc.get_status`               | `source_id`, `cdc_settings`, `require_ssl`                                                                  | an object                                        |
| `cdc.setup_resources`          | `source_id`, `setup`, `require_ssl`                                                                         | `{fields, error}`                                |
| `cdc.cleanup_resources`        | `source_id`, `cdc_settings`, `require_ssl`                                                                  | `null`                                           |
| `cdc.recreate_stream`          | `source_id`, `cdc_settings`, `default_schema`, `tables`, `require_ssl`                                      | an object                                        |
| `cdc.alter_tables`             | `source_id`, `cdc_settings`, `default_schema`, `require_ssl`, `schema`, `table`, `add`, `active_cdc_tables` | `null`                                           |
| `destination.check_postgres`   | none                                                                                                        | a `CheckFailure` value, or `null`                |
| `destination.check_motherduck` | none                                                                                                        | a `CheckFailure` value, or `null`                |
| `destination.run_test_step`    | `destination_type`, `integration_id`, `step` (the integration is also in `request.config.integrations`)     | `{name, description, result}`                    |

### Errors

`exception_for` in `remote_executor.py` turns a `GatewayError` into the exception that the view handles:

| Error                                                                                  | Raised in Django                                                                                                        |
| -------------------------------------------------------------------------------------- | ----------------------------------------------------------------------------------------------------------------------- |
| `source_error`, `host_not_allowed`, `bad_request` with `exception_type`                | The same class with the same message, when this process already imported it and the class takes the message as its text |
| The same, when the class cannot be rebuilt                                             | A `ConnectorGatewayError` subclass with the same class name, so the text classifiers read the same `Name: message`      |
| `token_refresh_required`                                                               | One refresh and one more call. A second refusal raises as above                                                         |
| `timeout`                                                                              | `ConnectorGatewayUnavailableError` with a timeout message                                                               |
| `child_crashed`, `resource_limit`, `busy`, `draining`, `unauthenticated`, or no answer | `ConnectorGatewayUnavailableError` with an unavailable message                                                          |
| `internal`, or `bad_request` without `exception_type`                                  | `ConnectorGatewayError` with the worker's message                                                                       |

The view helpers show the message of a `ConnectorGatewayUnavailableError` to the user and report the error.

## Run it locally

From the repo root:

```bash
CONNECTOR_GATEWAY_JWT_SECRETS=local-dev-connector-gateway-jwt \
CONNECTOR_GATEWAY_INSECURE_DEV=1 DEBUG=1 \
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
| `CONNECTOR_GATEWAY_DRAIN_SECONDS`      | `30`      | How long the worker waits for calls in flight after SIGTERM. A finite number. |
| `CONNECTOR_GATEWAY_TLS_CERT_FILE`      | none      | The listener's PEM certificate chain. Required unless the dev flag is set.    |
| `CONNECTOR_GATEWAY_TLS_KEY_FILE`       | none      | The listener's PEM private key. Required with the certificate.                |
| `CONNECTOR_GATEWAY_TLS_CLIENT_CA_FILE` | none      | When set, require a client certificate signed by this CA.                     |
| `CONNECTOR_GATEWAY_INSECURE_DEV`       | off       | Serve plaintext for a local run. Refused unless `DEBUG` is on.                |

## Ports

| Port   | Protocol              | Serves                                                                      |
| ------ | --------------------- | --------------------------------------------------------------------------- |
| `8815` | Arrow Flight over TLS | Connector calls and the `health` action                                     |
| `8001` | HTTP                  | `/_liveness`, `/_readiness` (503 at startup and while draining), `/metrics` |

## Metrics

- `connector_gateway_action_total{action,source_type,outcome}`: calls. `outcome` is `ok` or a `GatewayErrorKind`.
- `connector_gateway_action_duration_seconds{action,outcome}`: call duration.
- `connector_gateway_in_flight`: calls that run now.
- `connector_gateway_capacity`: calls that can run at the same time.
- `connector_gateway_busy_total`: calls refused because every slot was in use.

## Image

`Dockerfile` builds FROM the main PostHog image of the same commit, because the worker runs the source classes of that image.
It runs as the non-root `posthog` user under `tini`, with this directory as the build context.

## Tests

```bash
pytest services/connector-gateway/worker/tests
```

The `Run connector gateway worker tests` step of `.github/workflows/ci-python.yml` runs them when this directory or the modules it imports change.
The tests of the contract, the token and the Django settings are in `products/warehouse_sources/backend/connector_gateway/tests/` and run in the product's backend shard.
