# oauth-proxy

Cloudflare Worker behind `oauth.posthog.com`.
It gives OAuth clients a single set of endpoints in front of both PostHog Cloud regions (`us.posthog.com` and `eu.posthog.com`) and routes each request to the region the user belongs to.

Without it, every integration would have to ship two sets of OAuth URLs and ask users which region they are on before the flow starts.
The PostHog MCP server and PostHog Desktop both point at this worker, and new integrations should too.

The worker is stateless apart from a KV namespace (`AUTH_KV`) that remembers which region a flow picked and the client registrations it created in each region.
Access tokens are issued and validated only by the regional PostHog instances.
The one exception is the OpenID Connect ID token: the worker verifies the regional one and signs it again under its own issuer, because the claims a relying party checks (`iss` and `aud`) have to name this proxy and the client's own `client_id`. See [ID tokens](#id-tokens).

## Routes

| Method | Path                                      | Description                                                                        |
| ------ | ----------------------------------------- | ---------------------------------------------------------------------------------- |
| `GET`  | `/.well-known/oauth-authorization-server` | RFC 8414 metadata, fetched from US and rewritten to point at the proxy (10m cache) |
| `GET`  | `/.well-known/openid-configuration`       | OIDC discovery, fetched from US and rewritten the same way (10m cache)             |
| `GET`  | `/.well-known/jwks.json`                  | This proxy's signing keys, plus the regional keys                                  |
| `POST` | `/oauth/register`, `/register`            | RFC 7591 dynamic registration, run against both regions at once                    |
| `GET`  | `/oauth/authorize`, `/authorize`          | Region picker page, then redirect to the regional authorize endpoint               |
| `GET`  | `/oauth/callback/<regional_client_id>`    | Receives the regional callback and forwards it to the client's `redirect_uri`      |
| `POST` | `/oauth/token`, `/token`                  | Token exchange, routed by region                                                   |
| `POST` | `/oauth/revoke`                           | Routed by `client_id`, falls back to trying both regions                           |
| `POST` | `/oauth/introspect`                       | US first, then EU (a 200 with `active: false` counts as a miss)                    |
| `GET`  | `/oauth/userinfo`                         | Tries both regions with the bearer token                                           |
| `GET`  | `/oauth/scopes`                           | The grantable API scopes and what each covers, fetched from US (10m cache)         |
| `GET`  | `/static/fonts/*.woff2`                   | RoundHog faces for the region picker, bundled from `@posthog/brand`                |

Trailing slashes are optional; paths are normalized before matching.

## How a flow works

1. **Register.**
   `/oauth/register` forwards the registration to both regions in parallel and stores a `client:<id>` mapping in KV linking the US and EU `client_id` and `client_secret` pairs.
   The US `client_id` is handed back as the proxy `client_id`.
   The proxy's own `/oauth/callback/` is appended to the submitted `redirect_uris`.
   A regional server then also accepts `/oauth/callback/<client_id>/` for that application, with its own regional `client_id` and no other (see `OAuthApplication.redirect_uri_allowed` in Django).
2. **Authorize.**
   `/oauth/authorize` resolves the region, by cookie when it can and by asking when it cannot.
   Each region sets `ph_authenticated_us` or `ph_authenticated_eu` on the shared `posthog.com` domain while a session is live there, and clears it on logout.
   Exactly one of them means the answer is unambiguous, so the worker redirects without rendering anything.
   Both or neither is genuinely ambiguous, so it serves the static region picker instead, marking the region `ph_current_instance` names as last used.
   The page mirrors the app's login scene (`frontend/src/scenes/authentication/shared/authScene`): the same background, card, logo and buttons, restated in plain CSS because a Worker cannot import the app's tokens.
   It loads no third-party asset; the RoundHog faces it uses are bundled from `@posthog/brand` and served by this worker (see `src/handlers/fonts.ts`).
   The picker re-requests the same URL with `_region=us|eu` appended.

   Those two cookies are `HttpOnly` and `SameSite=Lax`. Nothing in the browser reads them, because the worker takes them from the request Cookie header, so `HttpOnly` keeps a script on any sibling `posthog.com` origin from reading or overwriting them. A browser withholds a `Strict` cookie on the cross-site top-level navigation an OAuth client arrives by, so `ph_current_instance` and the other `Strict` cookies never reach this worker. Only page JavaScript can read them.
   The worker stores the region choice in KV under the `client_id`, swaps in the regional `client_id`, replaces `redirect_uri` with the proxy callback for that regional `client_id`, and redirects to the region.
   For clients with a stored `redirect_uris` list, it also generates a nonce, stores the client's original `redirect_uri` and `state` under that nonce and the client's callback path, and sends the regional server that nonce as `state` instead of the client's own.
   For a client without a mapping, it records the region under the flow's PKCE `code_challenge` instead, because the region sends that client's code straight back to it.
   The challenge travels in the authorize URL, so the record also holds a hash of a random id the worker sets in the `__Host-ph_oauth_flow` cookie (`HttpOnly`, `SameSite=Lax`, one hour). A later authorize can move the record only with that cookie: the user can still switch regions in the picker, but nobody else can.

3. **Callback.**
   The regional server sends the user to `/oauth/callback/<regional_client_id>/` with the nonce from step 2 as `state`.
   The worker looks up the record under that path and nonce, so a code delivered on another client's path finds nothing and is refused.
   The shared `/oauth/callback/` is not routed.
   The worker deletes the record, then forwards every query param to the client's original `redirect_uri`, restoring the client's own `state`.
   The client never sees a regional URL, so its token request comes back through the proxy.
4. **Token.**
   `/oauth/token` looks up the region by `client_id`.
   It rewrites `client_id`, `client_secret`, and `redirect_uri` back to the values the regional server issued the code for, then forwards the request.

Only clients that registered through the proxy get callback interception.
Clients registered directly against a region keep their own `redirect_uri` and fall through to that region's validation.

### Region resolution at the token endpoint

- An `authorization_code` grant is routed by its code first. When the proxy forwards a callback
  (step 3), it records which region issued that code, keyed by the code's hash, for 10 minutes.
  A region selection keyed by `client_id` can't do this on its own: an integration that registers once and
  shares the `client_id` across its users would have a later user's authorize overwrite an
  earlier user's region before their code is exchanged.
- A client the proxy holds no mapping for, such as a CIMD client, has no code route.
  The authorize step records its region under the flow's PKCE `code_challenge`, and the token request finds it by hashing its `code_verifier`.
  Only the browser that started the flow can move that record (step 2). It may do so after the code is issued, so a code its region rejects is retried in the other region.
  Each token response to such a client also records the region that issued its `refresh_token`, read from `posthog_region`, so a refresh goes only to that region.
  A code exchange whose record cannot be written fails with a 503 rather than hand out a refresh token with no record.
  A request with no record falls back to the paths below. There, the proxy tries a client without a mapping in US first and then EU.
- Otherwise a KV hit on `client_id` is the fast path.
- `authorization_code` grants with no stored region are rejected rather than replayed against both regions, because sending an auth code to the wrong server would leak it.
- `refresh_token` grants treat a `client_id` selection as a first guess, since another user of
  the same client may have set it. A rejection is retried in the other region, which is safe
  because a refresh token means nothing to the region that didn't issue it. With no selection they
  try each region with the correctly rewritten `client_id`. Either way the winner is re-stored so
  the next refresh tries it first.
- When both regions reject a request, the 4xx is forwarded in preference to the 5xx: a 4xx carries the OAuth error code the client acts on, while a 5xx only means one region was unhealthy.

## ID tokens

A regional server signs an ID token with its own issuer (`https://us.posthog.com` or `https://eu.posthog.com`) and with the regional `client_id` as the audience.
A client that discovered this proxy knows neither value: it reads `https://oauth.posthog.com` as the issuer, and it holds the proxy `client_id`, which is the US one.
Both claims fail the checks a conformant OpenID relying party runs, and the audience is wrong for every EU user.

So `/oauth/token` verifies the regional ID token against that region's published keys, then signs the same claims again with this worker's key, under the proxy issuer and the client's own `client_id`.
`iat` and `exp` are copied rather than recomputed, so re-issuing can neither extend a token nor invent an authentication event.
Responses with no `id_token` pass through untouched, which covers the ID-JAG exchange and every client that did not request the `openid` scope.

The `client_id` a token request posts is not authenticated, so the proxy only signs it as the audience when the regional token was issued to a client id that belongs to it: the same id, or one side of its stored mapping.
Anything else is refused with a 500 rather than re-addressed, because the region authenticated a different client than the one the request named.
`/oauth/token` also rejects a body that repeats `client_id`, `grant_type`, `code`, `refresh_token`, `redirect_uri`, `code_verifier`, or `client_secret`.
The proxy reads the first value of a repeated parameter and Django reads the last, so a repeat is a way to make the two disagree about which client is exchanging the grant.

`/.well-known/jwks.json` publishes this worker's keys next to the regional ones.
The regional keys stay because the regional servers also sign the ID-JAG access tokens (`at+jwt`) that clients receive through this proxy.
Key ids differ, so a verifier selects the right key on its own.

### Signing keys

| Secret                        | Role                                                   |
| ----------------------------- | ------------------------------------------------------ |
| `OIDC_SIGNING_KEY`            | PKCS#8 PEM. Signs every ID token the proxy issues.     |
| `OIDC_SIGNING_KEY_INACTIVE_1` | PKCS#8 PEM. Published in JWKS, never used for signing. |

Generate a key with:

```sh
openssl genpkey -algorithm RSA -pkeyopt rsa_keygen_bits:2048 -outform PEM -out oidc-signing-key.pem
```

Pipe it into `wrangler secret put OIDC_SIGNING_KEY`, or paste the file's contents into the Cloudflare dashboard as a secret on the `oauth-proxy` worker.
The worker also accepts a PEM whose newlines are written as `\n`, matching how the Django `OIDC_RSA_PRIVATE_KEY` setting is stored.
Delete the local file once the secret is set.

To rotate, move the current key to `OIDC_SIGNING_KEY_INACTIVE_1`, set the new one as `OIDC_SIGNING_KEY`, and drop the old one after the longest ID token lifetime has passed.

Without `OIDC_SIGNING_KEY` the worker serves the regional ID token unchanged and logs `id_token: passthrough_no_signing_key`, so deploying the code before the secret exists degrades to today's behavior instead of failing token exchanges.

## KV keys

| Key                         | TTL     | Value                                                                                       |
| --------------------------- | ------- | ------------------------------------------------------------------------------------------- |
| `client:<proxy_id>`         | none    | US and EU `client_id`s, secrets, and registered `redirect_uris`                             |
| `region:<sha256>`           | 1 hour  | `us` or `eu`, stored under `client_id`                                                      |
| `callback:<sha256>`         | 1 hour  | The client's original `redirect_uri`, stored under `client_id`                              |
| `pending_callback:<sha256>` | 1 hour  | The client's original `redirect_uri` and `state`, under its callback path and a proxy nonce |
| `code_route:<sha256>`       | 10 min  | `us` or `eu`, `redirect_uri` and `client_id`, under the code a forwarded callback carried   |
| `pkce_route:<sha256>`       | 1 hour  | `us` or `eu` and the flow cookie's hash, under `client_id` and the PKCE `code_challenge`    |
| `refresh_route:<sha256>`    | 90 days | `us` or `eu`, under a refresh token issued to a client without a mapping                    |

Key material is SHA-256 hashed because `state` and the nonce are opaque and can exceed Cloudflare's 512 byte key limit.
`pending_callback:` records are deleted once `/oauth/callback` reads them, so a nonce is single-use.
KV is eventually consistent across Cloudflare's edge locations, so this single-use guarantee is best effort; the authorization code itself is still single-use at the regional server.

## Development

```sh
pnpm --filter @posthog/auth-proxy install
pnpm --filter @posthog/auth-proxy dev        # wrangler dev
pnpm --filter @posthog/auth-proxy test       # vitest
pnpm --filter @posthog/auth-proxy typecheck  # tsc --noEmit
pnpm --filter @posthog/auth-proxy cf-typegen # regenerate worker types
```

The worker always talks to production `us.posthog.com` and `eu.posthog.com`; there is no local-instance mode.
Local MCP development bypasses the proxy entirely, so you rarely need to run this service to work on a client.

Tests mock `fetch` and the KV namespace, so they need no Cloudflare credentials.
CI runs the typecheck and the test suite on any change under `services/oauth-proxy/` (see `.github/workflows/ci-oauth-proxy.yml`).

## Deploying

```sh
pnpm --filter @posthog/auth-proxy deploy
```

This needs Cloudflare credentials for the PostHog account.
The worker name, KV binding, and observability settings live in `wrangler.jsonc`.
Secrets are not in that file. wrangler has no declaration for a `secret put` secret, so `wrangler.jsonc` only names them in a comment and the typed contract lives on `Env` in `src/index.ts`.
