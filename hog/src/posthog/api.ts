import { z } from 'zod'

import { EXIT_NEEDS_PERSON, HogError, type ErrorPatch } from '@/core/errors'
import { parseLosslessJson } from '@/core/json'
import type { RuntimeFetch } from '@/core/runtime'
import { parseOrThrow, type Schema } from '@/core/schema'
import { VERSION } from '@/version'

import type { AccessKey } from './access-key'
import { hostUrl } from './host'
import type { KeySession } from './key-session'
import { challengedScopes, fewestScopes, isScopeName, stepUpCommand, workloadScopesHint } from './scope-challenge'

export const USER_AGENT = `hog/${VERSION}`
// Generous, because a HogQL query can run for minutes. It only stops a connection that hangs.
const REQUEST_TIMEOUT_MS = 10 * 60 * 1000

type Method = 'GET' | 'POST' | 'PATCH' | 'DELETE'

export interface HttpRequest {
    method: Method
    body?: unknown
    // Sent form encoded instead of `body`, as the OAuth endpoints expect.
    form?: Record<string, string>
    token?: string
    timeoutMs?: number
    // The request goes to the PostHog API, so its answer can carry notices (see `Notices.watch`).
    posthog?: boolean
    // `manual` returns a 3xx to the caller instead of sending the request again to its target.
    redirect?: RequestRedirect
}

export interface HttpResponse {
    status: number
    ok: boolean
    json: unknown
    text: string
    headers: Headers
}

// Sends one JSON request to PostHog. Any failure before the whole body arrives, including the
// deadline, is a `network_error`, so callers handle a dropped connection in one place.
export async function sendRequest(fetchFn: RuntimeFetch, url: URL, request: HttpRequest): Promise<HttpResponse> {
    const headers: Record<string, string> = {
        'Content-Type': request.form ? 'application/x-www-form-urlencoded' : 'application/json',
        'User-Agent': USER_AGENT,
    }
    if (request.token) {
        headers.Authorization = `Bearer ${request.token}`
    }
    let response: Response
    let text: string
    try {
        response = await fetchFn(url, {
            method: request.method,
            headers,
            body: request.form
                ? new URLSearchParams(request.form).toString()
                : request.body === undefined
                  ? undefined
                  : JSON.stringify(request.body),
            timeoutMs: request.timeoutMs ?? REQUEST_TIMEOUT_MS,
            posthogApi: request.posthog === true,
            redirect: request.redirect,
        })
        text = await response.text()
    } catch (error) {
        const reason = transportReason(error)
        throw new NetworkError(
            `hog couldn't reach ${url.origin}${reason === undefined ? '' : ` (${reason})`}.`,
            'Check the host and your network connection.',
            reason,
            proxyRefusal(error)
        )
    }
    // Callers check `json` against a schema of their own. A body that isn't JSON leaves it undefined.
    const json = text ? parseLosslessJson(text) : undefined
    return { status: response.status, ok: response.ok, json, text, headers: response.headers }
}

const TIMED_OUT = 'timed out'

// Bun's fetch message can hold a request header value, such as the whole Authorization header when
// the token has a character a header can't carry. So the reason comes only from the error's name or
// its code, like ENOTFOUND or CERT_HAS_EXPIRED, never from its message.
function transportReason(error: unknown): string | undefined {
    if (error instanceof Error && error.name === 'TimeoutError') {
        return TIMED_OUT
    }
    const code = error instanceof Error ? (error as Error & { code?: unknown }).code : undefined
    return typeof code === 'string' && /^[A-Z][A-Za-z0-9_]*$/.test(code) ? code : undefined
}

// Bun 1.4.3 and later reject a refused CONNECT with ERR_PROXY_TUNNEL and the proxy's status, where
// earlier versions return the proxy's answer as the response.
function proxyRefusal(error: unknown): number | undefined {
    const { code, status } = error instanceof Error ? (error as Error & { code?: unknown; status?: unknown }) : {}
    return code === 'ERR_PROXY_TUNNEL' && typeof status === 'number' ? status : undefined
}

export class NetworkError extends HogError {
    constructor(
        message: string,
        hint: string | undefined,
        readonly reason: string | undefined,
        readonly proxyStatus?: number
    ) {
        super('network_error', message, hint)
    }

    get timedOut(): boolean {
        return this.reason === TIMED_OUT
    }

    protected override copy(patch: ErrorPatch): NetworkError {
        return new NetworkError(patch.message ?? this.message, patch.hint ?? this.hint, this.reason, this.proxyStatus)
    }
}

export interface ApiErrorOptions {
    type?: string
    hint?: string
    details?: Readonly<Record<string, unknown>>
    serverDetail?: string
    exitCode?: number
    body?: unknown
}

export class ApiError extends HogError {
    readonly type: string | undefined
    readonly body: unknown

    constructor(
        readonly status: number,
        code: string,
        message: string,
        { type, hint, details, serverDetail, exitCode, body }: ApiErrorOptions = {}
    ) {
        super(code, message, hint, exitCode, details, serverDetail)
        this.type = type
        this.body = body
    }

    protected override copy(patch: ErrorPatch): ApiError {
        return new ApiError(this.status, this.code, patch.message ?? this.message, {
            type: this.type,
            hint: patch.hint ?? this.hint,
            details: this.details,
            serverDetail: this.serverDetail,
            exitCode: this.exitCode,
            body: this.body,
        })
    }
}

export function isTransient(error: HogError): boolean {
    return (
        error.code === 'network_error' ||
        error.code === 'refresh_failed' ||
        (error instanceof ApiError && (error.status === 429 || error.status >= 500))
    )
}

export type StepUp = (scopes: readonly string[]) => Promise<boolean>

// A 403, so callers that treat a missing scope as a missing detail keep working.
export function stepUpRequired(
    scopes: readonly string[],
    { host, message = `Your login needs ${scopes.join(', ')} for this.` }: { host?: string; message?: string } = {}
): ApiError {
    const named = scopes.filter(isScopeName)
    const command = stepUpCommand(named, host)
    return new ApiError(403, 'step_up_required', message, {
        hint: `Run \`${command}\` to add the scopes to your login, then run the command again.`,
        details: { scopes: named, command },
    })
}

// A key hog keeps names the command that replaces it, so an OAuth login isn't told to check a personal
// API key. A key from the environment or --dotenv-file is replaced where it was set, and a new login
// wouldn't take its place.
export function rejectedKeyHint(key: AccessKey, stored: boolean): string {
    if (!stored) {
        return 'Check that HOG_PERSONAL_API_KEY holds a valid personal API key.'
    }
    const { rejected, fix } = key.status()
    return `${rejected} Run \`${fix}\` to get a new one.`
}

// A DRF error body. `type` is the DRF error type, such as `validation_error`.
// A field of another type reads as missing, so the others still reach the error message.
const DRFErrorBody = z.object({
    type: z.string().optional().catch(undefined),
    code: z.string().optional().catch(undefined),
    detail: z.string().optional().catch(undefined),
})

export class PostHogApi {
    constructor(
        private readonly session: KeySession,
        private readonly fetchFn: RuntimeFetch,
        private readonly stepUp?: StepUp
    ) {}

    // Paths are relative to the project, so `query` is /api/environments/<project id>/query. A path
    // that starts with `/`, like `/api/users/@me/`, is relative to the host instead.
    private url(path: string): URL {
        const { host, projectId } = this.session.current
        // hostUrl keeps the path a self-hosted PostHog can sit under, which `new URL` would drop. A
        // path from a pagination link already starts with it.
        const root = hostUrl(host, '')
        let url: URL
        if (path.startsWith('/')) {
            url = path.startsWith(root.pathname) ? new URL(path, root) : hostUrl(host, path.slice(1))
        } else {
            url = new URL(path, hostUrl(host, `api/environments/${projectId}/`))
        }
        // A path from a link PostHog sent, such as `//other.example/`, must not carry the token elsewhere.
        if (url.origin !== root.origin) {
            throw new HogError('unexpected_response', `PostHog sent a link to another host: ${url.origin}.`)
        }
        return url
    }

    // Each call names the schema of the answer it expects, so a command never works with a shape
    // PostHog didn't send.
    get<T>(path: string, schema: Schema<T>, options: { timeoutMs?: number } = {}): Promise<T> {
        return this.request('GET', path, schema, undefined, options.timeoutMs)
    }

    post<T>(path: string, body: unknown, schema: Schema<T>, options: { timeoutMs?: number } = {}): Promise<T> {
        return this.request('POST', path, schema, body, options.timeoutMs)
    }

    patch<T>(path: string, body: unknown, schema: Schema<T>): Promise<T> {
        return this.request('PATCH', path, schema, body)
    }

    private async request<T>(
        method: Method,
        path: string,
        schema: Schema<T>,
        body?: unknown,
        timeoutMs?: number
    ): Promise<T> {
        const url = this.url(path)
        const send = (): Promise<HttpResponse> =>
            this.session.send(
                (token) => sendRequest(this.fetchFn, url, { method, body, token, timeoutMs, posthog: true }),
                (answer) => answer.status === 401
            )
        let response = await send()
        let missing = await this.missingScopes(response)
        const workload = this.session.current.status().kind === 'workload'
        // PostHog checks scopes before any work, so one retry is safe for a POST too.
        if (missing && !workload && (await this.stepUp?.(missing))) {
            response = await send()
            missing = await this.missingScopes(response)
        }
        if (missing && workload) {
            throw new ApiError(403, 'missing_scopes', `The job's token needs ${missing.join(', ')} for this.`, {
                hint: workloadScopesHint(missing),
                exitCode: EXIT_NEEDS_PERSON,
            })
        }
        if (missing) {
            throw stepUpRequired(missing, { host: this.session.current.host })
        }
        if (response.text && response.json === undefined) {
            const message = `PostHog answered with HTTP ${response.status} and a body that isn't JSON.`
            const hint = response.status === 404 ? 'Check the host and the project ID.' : undefined
            throw response.ok
                ? new HogError('unexpected_response', message, hint)
                : new ApiError(response.status, 'unexpected_response', message, { hint })
        }
        if (!response.ok) {
            throw this.failure(response.status, response.json)
        }
        return parseOrThrow(schema, response.json, {
            code: 'unexpected_response',
            context: `PostHog's answer to ${method} ${url.pathname} isn't what hog expects.`,
            hint: 'Check that the host runs a recent version of PostHog.',
        })
    }

    // A login that holds every challenged scope gets the plain 403, since adding them changes nothing.
    private async missingScopes(response: HttpResponse): Promise<string[] | undefined> {
        const challenged =
            response.status === 403 ? challengedScopes(response.headers.get('www-authenticate')) : undefined
        if (!challenged || !this.stepUp) {
            return challenged
        }
        const { scopesNotCovered } = await import('./scopes')
        const missing = scopesNotCovered(this.session.current.status().scopes ?? [], challenged)
        return missing.length > 0 ? fewestScopes(missing) : undefined
    }

    // For lookups that only add detail: a missing scope fails them without a prompt.
    withoutStepUp(): PostHogApi {
        return new PostHogApi(this.session, this.fetchFn)
    }

    private failure(status: number, body: unknown): ApiError {
        const error = DRFErrorBody.safeParse(body).data ?? {}
        const hints: Record<number, string> = {
            401: rejectedKeyHint(this.session.current, this.session.stored),
            403: 'Check that your login or key has access to this project.',
            404: 'Check the host and the project ID.',
        }
        return new ApiError(status, error.code ?? `http_${status}`, `PostHog answered with HTTP ${status}.`, {
            type: error.type,
            hint: hints[status],
            serverDetail: error.detail,
            body,
        })
    }
}
