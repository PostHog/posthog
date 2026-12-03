import { z } from 'zod'

import { PendingApprovalSchema, type PollOutcome } from '@/core/approval'
import { EXIT_FAILURE, EXIT_NEEDS_PERSON, HogError } from '@/core/errors'
import { escapeControls } from '@/core/output'
import { proxyFor, type ProxyRoute } from '@/core/proxy'
import type { Runtime } from '@/core/runtime'
import { parseOrThrow } from '@/core/schema'

import { NetworkError, type HttpResponse } from './api'
import { hostKey, HostSchema, hostUrl, regionOf, type Host } from './host'
import { ProjectIdSchema, type ProjectId } from './ids'
import { HOG_CLIENT_ID, OAuthErrorBody, OAuthLogin, oauthPost, TokenResponse } from './oauth'
import { stepUpCommand } from './scope-challenge'
import { OAuthRefreshTokenSchema } from './tokens'

const DEVICE_CODE_GRANT = 'urn:ietf:params:oauth:grant-type:device_code'

// What a new login asks for. hog sends this list explicitly, because a request without `scope`
// gets every scope hog's client may hold.
// `workload_trust_policy_request` grants nothing until an admin approves a request in the browser.
const LOGIN_WRITE_SCOPES = [
    'action',
    'alert',
    'annotation',
    'cohort',
    'dashboard',
    'data_catalog',
    'endpoint',
    'error_tracking',
    'event_definition',
    'experiment',
    'external_data_source',
    'feature_flag',
    'heatmap',
    'hog_flow',
    'hog_function',
    'insight',
    'insight_variable',
    'llm_skill',
    'marketing_analytics',
    'notebook',
    'person',
    'product_enablement',
    'project',
    'property_definition',
    'replay_scanner',
    'session_recording_playlist',
    'signal_scout',
    'subscription',
    'survey',
    'task',
    'warehouse_view',
    'workload_trust_policy_request',
]
const LOGIN_READ_SCOPES = [
    'activity_log',
    'batch_export',
    'billing',
    'business_knowledge',
    'dashboard_template',
    'early_access_feature',
    'evaluation',
    'experiment_saved_metric',
    'group',
    'health_issue',
    'integration',
    'llm_prompt',
    'logs',
    'mcp_analytics',
    'organization',
    'organization_member',
    'query',
    'session_recording',
    'ticket',
    'tracing',
    'user',
    'warehouse_table',
    'web_analytics',
]
const LOGIN_IDENTITY_SCOPES = ['openid', 'profile', 'email']
export const LOGIN_SCOPES: readonly string[] = [
    ...LOGIN_IDENTITY_SCOPES,
    ...LOGIN_WRITE_SCOPES.map((object) => `${object}:write`),
    ...LOGIN_READ_SCOPES.map((object) => `${object}:read`),
]

// What `hog auth login --read-only` asks for: the same objects, read access only.
export const READ_ONLY_LOGIN_SCOPES: readonly string[] = [
    ...LOGIN_IDENTITY_SCOPES,
    ...[...LOGIN_WRITE_SCOPES, ...LOGIN_READ_SCOPES].map((object) => `${object}:read`),
]

// A login the person still has to approve in the browser. `deviceCode` redeems the tokens once
// they approve, so it stays in a private file and never reaches the output.
export const PendingLoginSchema = PendingApprovalSchema.extend({
    host: HostSchema,
    deviceCode: z.string(),
    userCode: z.string(),
    scopes: z.array(z.string()),
    requiredScopes: z.array(z.string()).default([]),
    // The project whose login a step-up adds scopes to, which `--wait` can run without naming.
    projectId: ProjectIdSchema.optional(),
})

export type PendingLogin = z.output<typeof PendingLoginSchema>

// PostHog refuses a client it hasn't verified with `unauthorized_client`, and its description says why.
function unauthorizedClient(host: Host, body: OAuthError | undefined): HogError | undefined {
    if (body?.error !== 'unauthorized_client' || body.error_description === undefined) {
        return undefined
    }
    return new HogError(
        'login_unavailable',
        `${host} won't log hog in: ${escapeControls(body.error_description)}`,
        `Set ${PERSONAL_KEY} instead.`
    )
}

type OAuthError = z.output<typeof OAuthErrorBody>

const PERSONAL_KEY = 'HOG_PERSONAL_API_KEY, with the project ID in posthog.json as "projectId" or in HOG_PROJECT_ID'

const PROXY_REFUSALS: ReadonlySet<number> = new Set([403, 407])
const UNREACHABLE_PROXY: ReadonlySet<string> = new Set([
    'ConnectionRefused',
    'ECONNREFUSED',
    'ENOTFOUND',
    'EAI_AGAIN',
    'EHOSTUNREACH',
    'ENETUNREACH',
    'FailedToOpenSocket',
])
const DROPPED: ReadonlySet<string> = new Set(['ECONNRESET', 'ConnectionClosed'])

interface LoginNetwork {
    host: Host
    proxy: ProxyRoute | undefined
    retry: string
}

function throughProxy(proxy: ProxyRoute): string {
    return proxy.origin ? `the proxy at ${proxy.origin}` : `the proxy in ${proxy.variable}`
}

function allowHost({ host, proxy }: LoginNetwork): string {
    const url = new URL(host)
    const check = regionOf(host) === undefined ? `Check that ${host} is the right host. ` : ''
    const allow = proxy
        ? `Allow ${url.host} through ${throughProxy(proxy)}, which hog uses because ${proxy.variable} is set, or add ${url.hostname} to ${proxy.noProxyVariable} if hog can reach it directly.`
        : `Allow ${url.host} through the firewall or network policy that blocks it. If this network sends requests through a proxy, set ${url.protocol === 'https:' ? 'HTTPS_PROXY' : 'HTTP_PROXY'} to it.`
    return `${check}${allow}`
}

function unreachable(network: LoginNetwork, failure: string, hint: string, exitCode = EXIT_FAILURE): HogError {
    const { host, proxy, retry } = network
    return new HogError(
        'host_unreachable',
        `hog couldn't reach ${host} to start a login: ${failure}`,
        `${hint} Then run \`${retry}\` again.`,
        exitCode,
        { host, proxy: proxy?.origin ?? null }
    )
}

function proxyRefused(network: LoginNetwork & { proxy: ProxyRoute }, status: number, refusedBy: string): HogError {
    const { proxy } = network
    const hint =
        status === 407
            ? `Put the user name and password for ${throughProxy(proxy)} in ${proxy.variable}, as http://user:password@host:port.`
            : allowHost(network)
    return unreachable(network, `${refusedBy} refused the connection with HTTP ${status}.`, hint, EXIT_NEEDS_PERSON)
}

// Bun's fetch returns a proxy's refusal of the tunnel as if PostHog sent it. PostHog's login view refuses
// with an OAuth error body, but its region block doesn't, so a 403 without one can come from either.
function notStarted(network: LoginNetwork, response: HttpResponse, error: OAuthError | undefined): HogError {
    const { host, proxy, retry } = network
    const fromPostHog = error?.error !== undefined
    if (proxy && !fromPostHog && PROXY_REFUSALS.has(response.status)) {
        const refusedBy =
            response.status === 407 ? throughProxy(proxy) : `${throughProxy(proxy)}, or PostHog behind it,`
        return proxyRefused({ ...network, proxy }, response.status, refusedBy)
    }
    const reason = error?.error_description ? ` ${escapeControls(error.error_description)}` : ''
    const hint =
        regionOf(host) === undefined
            ? `Check the host. A self-hosted PostHog must be able to reach posthog.com to log hog in. Otherwise set ${PERSONAL_KEY}.`
            : response.status >= 500
              ? `Run \`${retry}\` again in a minute.`
              : fromPostHog
                ? `Run \`${retry}\` again later. If PostHog keeps refusing, set ${PERSONAL_KEY}.`
                : `The answer has no PostHog error in it, so a firewall between hog and ${new URL(host).host} may have sent it. If so, allow the host through it. Otherwise set ${PERSONAL_KEY}.`
    return new HogError(
        'login_unavailable',
        `${host} didn't start a login: it answered with HTTP ${response.status}.${reason}`,
        hint
    )
}

function connectionFailed(network: LoginNetwork, error: NetworkError): HogError {
    const { host, proxy, retry } = network
    const code = ` (${error.reason})`
    if (error.proxyStatus !== undefined && proxy && PROXY_REFUSALS.has(error.proxyStatus)) {
        return proxyRefused({ ...network, proxy }, error.proxyStatus, throughProxy(proxy))
    }
    // A timeout can pass, so it stays a `network_error` that callers may retry.
    if (error.timedOut) {
        return new HogError(
            'network_error',
            `${host} didn't answer in time, so hog couldn't start a login.`,
            `Run \`${retry}\` again. If it keeps timing out, something may be dropping the connection. ${allowHost(network)}`,
            undefined,
            { host, proxy: proxy?.origin ?? null }
        )
    }
    const reason = error.reason ?? ''
    if (proxy && UNREACHABLE_PROXY.has(reason)) {
        return unreachable(
            network,
            `hog couldn't connect to ${throughProxy(proxy)}${code}.`,
            `Check that ${throughProxy(proxy)} is running and that ${proxy.variable} names it.`
        )
    }
    if (proxy && DROPPED.has(reason)) {
        return unreachable(network, `${throughProxy(proxy)} closed the connection${code}.`, allowHost(network))
    }
    if (!proxy && (UNREACHABLE_PROXY.has(reason) || DROPPED.has(reason))) {
        return unreachable(network, `the connection failed${code}.`, allowHost(network))
    }
    return error
}

async function requestDeviceCode(
    runtime: Runtime,
    network: LoginNetwork,
    form: Record<string, string>
): Promise<HttpResponse> {
    try {
        return await oauthPost(runtime, network.host, 'oauth/device-authorization/', form)
    } catch (error) {
        throw error instanceof NetworkError ? connectionFailed(network, error) : error
    }
}

// A new login has no earlier refresh token or project to fall back on.
const DeviceTokenResponse = TokenResponse.extend({
    refresh_token: OAuthRefreshTokenSchema,
    scoped_teams: z.tuple([ProjectIdSchema], ProjectIdSchema),
})

const DeviceAuthorizationResponse = z.object({
    device_code: z.string().min(1),
    user_code: z.string().min(1),
    verification_uri: z.string().min(1),
    verification_uri_complete: z.string().optional(),
    expires_in: z.number().positive(),
    interval: z.number().optional(),
})

// hog opens the approval page only on the host it logs in to. A server that names another origin could
// send the person to a look-alike page, and the code check wouldn't catch it: that server chose the code.
function approvalUrl(host: Host, userCode: string, named: string): string {
    if (URL.canParse(named) && new URL(named).origin === hostKey(host)) {
        return named
    }
    const url = hostUrl(host, 'device')
    url.searchParams.set('code', userCode)
    return url.toString()
}

export interface DeviceLoginRequest {
    scopes: readonly string[]
    requiredScopes: readonly string[]
    command: string
    projectId?: ProjectId
}

export async function startDeviceLogin(
    runtime: Runtime,
    host: Host,
    request: DeviceLoginRequest
): Promise<PendingLogin> {
    const { scopes, requiredScopes, command, projectId } = request
    // `hog auth add` without scopes is a usage error, so a step-up starts over with its scopes.
    const retry = requiredScopes.length > 0 ? stepUpCommand(requiredScopes, host) : command
    const network = { host, proxy: proxyFor(runtime.env, new URL(host)), retry }
    const response = await requestDeviceCode(runtime, network, {
        client_id: HOG_CLIENT_ID,
        scope: scopes.join(' '),
        ...(requiredScopes.length > 0 ? { required_scopes: requiredScopes.join(' ') } : {}),
    })
    if (response.status === 429) {
        throw new HogError(
            'login_rate_limited',
            `${host} refused to start another login for now.`,
            `Wait a minute, then run \`${retry}\` again.`
        )
    }
    const error = OAuthErrorBody.safeParse(response.json).data
    const refused = unauthorizedClient(host, error)
    if (refused) {
        throw refused
    }
    if (error?.error === 'invalid_scope') {
        throw new HogError(
            'invalid_scope',
            `${host} won't give hog these scopes: ${escapeControls(error.error_description ?? 'no reason given')}`,
            'A self-hosted PostHog can be too old for newer scopes. Set HOG_PERSONAL_API_KEY and HOG_PROJECT_ID to use a personal API key instead.'
        )
    }
    const body = response.ok ? DeviceAuthorizationResponse.safeParse(response.json).data : undefined
    if (body === undefined) {
        throw notStarted(network, response, error)
    }
    return {
        host,
        deviceCode: body.device_code,
        userCode: body.user_code,
        url: approvalUrl(host, body.user_code, body.verification_uri_complete ?? body.verification_uri),
        expiresAt: runtime.now() + body.expires_in * 1000,
        intervalSeconds: body.interval ?? 5,
        scopes: [...scopes],
        requiredScopes: [...requiredScopes],
        ...(projectId === undefined ? {} : { projectId }),
    }
}

// An older self-hosted PostHog ignores `required_scopes`, so hog checks the approved scopes itself.
async function refuseWithoutRequiredScopes(
    runtime: Runtime,
    login: OAuthLogin,
    requiredScopes: readonly string[]
): Promise<void> {
    if (requiredScopes.length === 0) {
        return
    }
    const { scopesNotCovered } = await import('./scopes')
    const missing = scopesNotCovered(login.scopes, requiredScopes)
    if (missing.length === 0) {
        return
    }
    await login.logout(runtime)
    throw new HogError(
        'scopes_not_granted',
        `The approval didn't include ${missing.join(', ')}, so hog kept your current login.`,
        `Run \`${stepUpCommand(missing, login.host)}\` and keep these scopes when you approve it.`
    )
}

// One poll of the token endpoint, read the way RFC 8628 section 3.5 describes.
export async function pollDeviceLogin(
    runtime: Runtime,
    pending: PendingLogin,
    timeoutMs: number,
    command: string
): Promise<PollOutcome<OAuthLogin>> {
    const response = await oauthPost(
        runtime,
        pending.host,
        'oauth/token/',
        { grant_type: DEVICE_CODE_GRANT, device_code: pending.deviceCode, client_id: HOG_CLIENT_ID },
        timeoutMs
    )
    // A rate limit asks for slower polling, the same as RFC 8628's slow_down.
    if (response.status === 429) {
        return { state: 'slow_down' }
    }
    if (response.status >= 500) {
        return { state: 'retry', reason: `PostHog answered with HTTP ${response.status}.` }
    }
    if (response.ok) {
        const body = parseOrThrow(DeviceTokenResponse, response.json, {
            code: 'unexpected_response',
            context: "PostHog approved the login, but its answer isn't what hog expects.",
            hint: `Run \`${command}\` to start again.`,
        })
        const [projectId] = body.scoped_teams
        const login = OAuthLogin.fromTokens(runtime, body, { host: pending.host, projectId, scopes: pending.scopes })
        await refuseWithoutRequiredScopes(runtime, login, pending.requiredScopes)
        return { state: 'approved', value: login }
    }
    const body = OAuthErrorBody.safeParse(response.json).data
    switch (body?.error) {
        case 'authorization_pending':
            return { state: 'pending' }
        case 'slow_down':
            return { state: 'slow_down' }
        case 'access_denied':
            return { state: 'rejected' }
        case 'expired_token':
            return { state: 'expired' }
    }
    const refused = unauthorizedClient(pending.host, body)
    if (refused) {
        throw refused
    }
    throw new HogError(
        'login_failed',
        `PostHog rejected the login with HTTP ${response.status}.`,
        `Run \`${command}\` to start again.`
    )
}
