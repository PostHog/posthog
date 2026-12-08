import { serveStatic } from '@hono/node-server/serve-static'
import type { Hono } from 'hono'

import { isLocalApi } from '@/lib/constants'
import { corsHeadersForOAuthMetadata, oauthMetadataPreflightResponse } from '@/lib/oauth-metadata-cors'
import { buildRedirectUrl, getPublicUrl, matchAuthServerRedirect } from '@/lib/routing'
import { getAdvertisedOAuthScopes } from '@/tools/toolDefinitions'

import type { Lifecycle } from './app'
import { AUTH_REDIRECT_PATHS, getAuthorizationServerUrl, MCP_DOCS_URL } from './constants'
import { InterviewRecruitment } from './interview-recruitment'
import { register } from './metrics'
import type { HonoCtx, RedisWithPing } from './types'

const WELL_KNOWN_PREFIX = '/.well-known/oauth-protected-resource'
const OPENAI_CHALLENGE_TOKEN = 'pRLV9JYbPOF5Dy039v3Rn3-qrMuKqZ2_4SsX9GoL9aU'
const MUSE_CHALLENGE_TOKEN = '5e793573d164f4dde673230b30b881493267f7e5036340c31bdef7d50ee73afc'
// Cap on Redis ping for readiness checks. Long enough to ride out a normal hop,
// short enough that a tarpit doesn't block kubelet probes.
const READYZ_REDIS_TIMEOUT_MS = 500

const healthHandler = (c: HonoCtx): Response => c.json({ status: 'ok' }, 200, { 'Cache-Control': 'no-store' })

function readyzHandler(redis: RedisWithPing, lifecycle: Lifecycle) {
    return async (c: HonoCtx): Promise<Response> => {
        // Flip readiness off as soon as SIGTERM lands so kube-proxy evicts us
        // before we start refusing connections.
        if (lifecycle.shuttingDown) {
            return c.json({ status: 'shutting_down' }, 503)
        }
        try {
            const probe = redis.ping
                ? redis.ping().then((v) => v === 'PONG')
                : redis.set('mcp:health:__readyz', 'ok', 'EX', 10).then((v) => v !== null)
            const ok = await Promise.race([
                probe,
                new Promise<false>((resolve) => setTimeout(() => resolve(false), READYZ_REDIS_TIMEOUT_MS)),
            ])
            if (!ok) {
                return c.json({ status: 'error', redis: 'unhealthy' }, 503)
            }
            return c.json({ status: 'ok', redis: 'healthy' })
        } catch {
            return c.json({ status: 'error', redis: 'unreachable' }, 503)
        }
    }
}

// RFC 9728: insert `/.well-known/oauth-protected-resource` between host and
// resource path. The resource URL the metadata advertises has to match what
// the client connected on, so we derive it from the request rather than
// hard-coding the host.
const wellKnownHandler = (c: HonoCtx): Response => {
    const preflight = oauthMetadataPreflightResponse(c.req.raw)
    if (preflight) {
        return preflight
    }

    const url = new URL(c.req.url)
    const resourcePath = url.pathname.slice(WELL_KNOWN_PREFIX.length) || '/'
    const resourceUrl = getPublicUrl(c.req.raw)
    resourceUrl.pathname = resourcePath
    resourceUrl.search = ''

    return c.json(
        {
            resource: resourceUrl.toString().replace(/\/$/, ''),
            authorization_servers: [getAuthorizationServerUrl()],
            scopes_supported: getAdvertisedOAuthScopes(),
            bearer_methods_supported: ['header'],
        },
        200,
        { 'Cache-Control': 'public, max-age=3600', ...corsHeadersForOAuthMetadata(c.req.raw) }
    )
}

const authRedirectHandler = (c: HonoCtx): Response => {
    const url = new URL(c.req.url)
    const redirect = matchAuthServerRedirect(url.pathname)
    if (!redirect) {
        return c.notFound() as unknown as Response
    }
    const redirectTo = buildRedirectUrl(getAuthorizationServerUrl(), url.pathname, url.search, redirect)
    return c.redirect(redirectTo, redirect.status) as unknown as Response
}

/**
 * Routes that don't require authentication: landing, healthchecks, OAuth
 * resource metadata, MCP UI app static assets, and auth-server fallback redirects.
 */
export function registerPublicRoutes(app: Hono, redis: RedisWithPing, lifecycle: Lifecycle): void {
    // The client (e.g. Claude Desktop) caches UI app bundles, so after rebuilding them
    // locally it can keep serving the old version and your changes won't show up.
    // Disable caching in dev so rebuilds are always reflected.
    // Prod keeps its default caching.
    app.use('/ui-apps/*', async (c, next) => {
        await next()
        // The app frame loads images with crossorigin="anonymous" so WebGL can draw them, and the browser rejects a
        // cross-origin image that has no Access-Control-Allow-Origin header. public/_headers sets the same header on
        // Cloudflare.
        c.header('Access-Control-Allow-Origin', '*')
        if (isLocalApi()) {
            c.header('Cache-Control', 'no-store')
        }
    })

    // MCP UI app static assets. The CF runtime serves these via the Workers
    // Static Assets binding (`wrangler.jsonc`'s `assets.directory: ./public/`);
    // here we serve them from disk so the same `${MCP_APPS_BASE_URL}/ui-apps/...`
    // URL pattern works on both runtimes.
    app.use('/ui-apps/*', serveStatic({ root: './public' }))

    const interviews = new InterviewRecruitment(redis)
    app.get('/interview/:id', async (c) => {
        if (c.req.raw.method === 'HEAD') {
            return c.body(null, 405)
        }
        c.header('Cache-Control', 'no-store')
        c.header('Referrer-Policy', 'no-referrer')
        try {
            const url = await interviews.openBookingLink(c.req.param('id'))
            return url ? c.redirect(url, 302) : c.notFound()
        } catch {
            return c.body(null, 503)
        }
    })

    app.get('/', (c) => c.redirect(MCP_DOCS_URL, 302) as unknown as Response)
    app.get('/.well-known/openai-apps-challenge', (c) => c.text(OPENAI_CHALLENGE_TOKEN))
    app.get(`/.well-known/muse-challenge/${MUSE_CHALLENGE_TOKEN}`, (c) =>
        c.text(`muse-challenge=${MUSE_CHALLENGE_TOKEN}`)
    )
    app.get('/health', healthHandler)
    app.get('/healthz', healthHandler)
    app.get('/readyz', readyzHandler(redis, lifecycle))
    app.get('/metrics', async (c) => {
        c.header('Content-Type', register.contentType)
        return c.body(await register.metrics())
    })

    app.all(WELL_KNOWN_PREFIX, wellKnownHandler)
    app.all(`${WELL_KNOWN_PREFIX}/*`, wellKnownHandler)

    for (const path of AUTH_REDIRECT_PATHS) {
        app.all(path, authRedirectHandler)
    }
}
