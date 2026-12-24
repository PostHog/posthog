# Credentials service development guide

Read [README.md](README.md) before you change the API, auth, storage or metrics.

The secrets UI in `PostHog/secrets` (the Credentials page, Docs and API reference tabs) holds a hand-written copy of this service's contract.
Nothing checks that the copy matches the code.
A change to any item in the table below must update `README.md` in the same PR.
Flag the change in the PR description for a follow-up PR in `PostHog/secrets` that updates the copy in `packages/web`.

| Change in this service                                                                                                                                    | Update in `PostHog/secrets`                                                                                                               |
| --------------------------------------------------------------------------------------------------------------------------------------------------------- | ----------------------------------------------------------------------------------------------------------------------------------------- |
| HTTP routes, params, bodies, response shapes and error codes (`src/http/*`, `src/resolve.ts`, `src/integrations/validation.ts`, `record.ts`, `errors.ts`) | `packages/web/src/components/docs/platform-api.ts` and `integrations-api.ts`. Each file has a header with the source master sha. Bump it. |
| Token claims, audiences, and deployment policy ops and kinds (`src/auth/*`, `policy.ts`)                                                                  | `packages/web/src/components/docs/integrations-docs.tsx` and `platform-docs.tsx`, and the two API data files above                        |
| Provider registry kinds and `__PROVIDER_*` secret names (`src/providers/*`)                                                                               | `packages/web/src/lib/integration-providers.ts` (`INTEGRATION_PROVIDERS`)                                                                 |
| Metric names and labels (`src/metrics.ts`, `src/integrations/metrics.ts`, `src/audit/metrics.ts`)                                                         | `packages/web/src/lib/credentials-links.ts` (`PLATFORM_METRICS`, `INTEGRATION_METRICS`)                                                   |
| Properties of the `$credentials_access` audit export event (`src/audit/exporter.ts`)                                                                      | `packages/web/src/lib/credentials-links.ts` (the SQL in `integrationsByKindQuery` and `integrationOperationsQuery`)                       |
| Secret layout and control entries (`__CALLER_KEY_*`, `__ALLOWED_SECRETS_*`, `__PROVIDER_*`, `*_FALLBACKS`, `CREDENTIALS_RECOVERY_KEYS`)                   | `packages/core/src/credentials.ts` and the docs pages                                                                                     |
| Python client usage (`posthog/credentials_service/`, `get_or_settings`, `CredentialsCaller`)                                                              | `packages/web/src/components/platform-overview.tsx` (the code example)                                                                    |
