import { mockInternalFetch } from '~/tests/helpers/mocks/request.mock'

import { KeyObject, generateKeyPairSync, verify } from 'node:crypto'
import { mkdtempSync, rmSync, writeFileSync } from 'node:fs'
import { tmpdir } from 'node:os'
import { join } from 'node:path'

import { parseJSON } from '~/common/utils/json-parse'
import { logger } from '~/common/utils/logger'
import { FetchResponse } from '~/common/utils/request'

import {
    CREDENTIALS_SERVICE_KEY_RETRY_MS,
    CREDENTIALS_SERVICE_MAX_REFS,
    CREDENTIALS_SERVICE_MAX_RESPONSE_BYTES,
    CREDENTIALS_SERVICE_REQUEST_TIMEOUT_MS,
    CredentialsServiceClient,
    CredentialsServiceErrorKind,
    isAllowedServiceUrl,
} from './credentials-service-client'

const SERVICE_URL = 'http://credentials-service.test:8080/'
const JTI_PATTERN = /^[A-Za-z0-9_-]{16,128}$/

type DecodedToken = {
    header: Record<string, unknown>
    claims: Record<string, any>
    signingInput: string
    signature: Buffer
}

function decodeToken(token: string): DecodedToken {
    const [header, claims, signature] = token.split('.')
    return {
        header: parseJSON(Buffer.from(header, 'base64url').toString()),
        claims: parseJSON(Buffer.from(claims, 'base64url').toString()),
        signingInput: `${header}.${claims}`,
        signature: Buffer.from(signature, 'base64url'),
    }
}

function jsonResponse(status: number, body: unknown): FetchResponse {
    const text = JSON.stringify(body)
    return {
        status,
        headers: {},
        json: () => Promise.resolve(parseJSON(text)),
        text: () => Promise.resolve(text),
        dump: () => Promise.resolve(),
    }
}

function textResponse(status: number, text: string): FetchResponse {
    return {
        status,
        headers: {},
        json: () => Promise.reject(new SyntaxError('Unexpected token')),
        text: () => Promise.resolve(text),
        dump: () => Promise.resolve(),
    }
}

function failingBodyResponse(status: number, errorName: string): FetchResponse {
    const fail = (): Promise<never> => Promise.reject(Object.assign(new Error('body read failed'), { name: errorName }))
    return { status, headers: {}, json: fail, text: fail, dump: () => Promise.resolve() }
}

function sentToken(callIndex = 0): string {
    const headers = mockInternalFetch.mock.calls[callIndex][1]!.headers as Record<string, string>
    return headers.Authorization.replace(/^Bearer /, '')
}

const RESOLVED_RECORD = {
    record: {
        id: '0f9c4d53-56d5-4c86-9e44-0e4b8a1d5a10',
        legacy_id: 7,
        reference: '7',
        team_id: 1,
        kind: 'slack',
        integration_id: 'T000',
        config: { scope: 'chat:write' },
        errors: '',
        created_at: '2024-01-01T00:00:00.000Z',
        created_by_id: null,
        auth_type: 'oauth',
        display_name: 'Example workspace',
        is_source_row: false,
        version: 3,
    },
    credentials: { access_token: 'xoxb-fake-access-token' },
    expires_at: null,
}

describe('CredentialsServiceClient', () => {
    let keyDir: string
    let keyPath: string
    let publicKey: KeyObject
    let privateKeyPem: string

    beforeAll(() => {
        const pair = generateKeyPairSync('ed25519')
        publicKey = pair.publicKey
        privateKeyPem = pair.privateKey.export({ type: 'pkcs8', format: 'pem' }).toString()
        keyDir = mkdtempSync(join(tmpdir(), 'credentials-service-client-'))
        keyPath = join(keyDir, 'signing.pem')
        writeFileSync(keyPath, privateKeyPem)
    })

    afterAll(() => {
        rmSync(keyDir, { recursive: true, force: true })
    })

    beforeEach(() => {
        mockInternalFetch.mockReset()
        // By default the service has no row for any requested ref.
        mockInternalFetch.mockImplementation((_url, options) =>
            Promise.resolve(
                jsonResponse(200, { records: {}, missing: parseJSON(options!.body as string).refs, errors: {} })
            )
        )
    })

    afterEach(() => {
        jest.useRealTimers()
    })

    function client(overrides: Partial<{ url: string; keyPath: string }> = {}): CredentialsServiceClient {
        return new CredentialsServiceClient({
            CREDENTIALS_SERVICE_URL: overrides.url ?? SERVICE_URL,
            CREDENTIALS_SERVICE_INTEGRATIONS_SIGNING_KEY_PATH: overrides.keyPath ?? keyPath,
        })
    }

    it('sends a signed EdDSA token that names the team, the resolve op and the refs', async () => {
        jest.useFakeTimers({ now: new Date('2026-06-01T12:00:00.500Z'), doNotFake: ['nextTick', 'setImmediate'] })

        await client().resolve(42, ['9', '10', '9'])

        expect(mockInternalFetch).toHaveBeenCalledTimes(1)
        const [url, options] = mockInternalFetch.mock.calls[0]
        expect(url).toBe('http://credentials-service.test:8080/v1/integrations/resolve')
        expect(options).toMatchObject({
            method: 'POST',
            timeoutMs: CREDENTIALS_SERVICE_REQUEST_TIMEOUT_MS,
            maxResponseBytes: CREDENTIALS_SERVICE_MAX_RESPONSE_BYTES,
        })
        expect(parseJSON(options!.body as string)).toEqual({ refs: ['10', '9'] })

        const token = decodeToken(sentToken())
        expect(token.header).toEqual({ alg: 'EdDSA', typ: 'JWT' })
        const issuedAt = Math.floor(new Date('2026-06-01T12:00:00.500Z').getTime() / 1000)
        expect(token.claims).toEqual({
            aud: 'posthog:credentials_service:integrations',
            iat: issuedAt,
            exp: issuedAt + 60,
            jti: expect.stringMatching(JTI_PATTERN),
            ops: ['resolve'],
            caller: 'cdp',
            owner: { type: 'team', id: 42 },
            refs: ['10', '9'],
        })
        expect(verify(null, Buffer.from(token.signingInput), publicKey, token.signature)).toBe(true)
    })

    it('mints a new jti for each request', async () => {
        const instance = client()
        await instance.resolve(1, ['1'])
        await instance.resolve(1, ['1'])
        await instance.resolve(1, ['1'])

        const jtis = [0, 1, 2].map((call) => decodeToken(sentToken(call)).claims.jti)
        expect(new Set(jtis).size).toBe(3)
    })

    it('uses a caller name given to the constructor', async () => {
        const instance = new CredentialsServiceClient(
            { CREDENTIALS_SERVICE_URL: SERVICE_URL, CREDENTIALS_SERVICE_INTEGRATIONS_SIGNING_KEY_PATH: keyPath },
            'cdp-shadow'
        )
        await instance.resolve(1, ['1'])

        expect(decodeToken(sentToken()).claims.caller).toBe('cdp-shadow')
    })

    it.each([
        ['exactly the limit', CREDENTIALS_SERVICE_MAX_REFS, 0, true],
        ['the limit with duplicates past it', CREDENTIALS_SERVICE_MAX_REFS, 5, true],
        ['one past the limit', CREDENTIALS_SERVICE_MAX_REFS + 1, 0, false],
    ])('handles %s', async (_name, distinct, duplicates, sends) => {
        const refs = Array.from({ length: distinct }, (_, i) => String(i + 1))
        refs.push(...refs.slice(0, duplicates))

        const call = client().resolve(1, refs)

        if (sends) {
            await expect(call).resolves.toMatchObject({ ok: true })
            expect(parseJSON(mockInternalFetch.mock.calls[0][1]!.body as string).refs).toHaveLength(distinct)
            expect(decodeToken(sentToken()).claims.refs).toHaveLength(distinct)
        } else {
            await expect(call).rejects.toThrow(RangeError)
            expect(mockInternalFetch).not.toHaveBeenCalled()
        }
    })

    it.each([
        ['a zero team id', 0, ['1']],
        ['a negative team id', -3, ['1']],
        ['a fractional team id', 1.5, ['1']],
        ['a reference with a leading zero', 1, ['01']],
        ['an uppercase UUID reference', 1, ['0F9C4D53-56D5-4C86-9E44-0E4B8A1D5A10']],
        ['a legacy id past the safe-integer range in a mixed batch', 1, ['7', '9007199254740992']],
        ['a legacy id of 20 digits', 1, ['12345678901234567890']],
    ])('throws for %s without a request', async (_name, teamId, refs) => {
        await expect(client().resolve(teamId, refs)).rejects.toThrow(RangeError)
        expect(mockInternalFetch).not.toHaveBeenCalled()
    })

    it('returns an empty result for no refs without a request', async () => {
        await expect(client().resolve(1, [])).resolves.toEqual({ ok: true, records: {}, missing: [], errors: {} })
        expect(mockInternalFetch).not.toHaveBeenCalled()
    })

    it('returns the records, missing refs and per-ref errors of the service', async () => {
        mockInternalFetch.mockResolvedValue(
            jsonResponse(200, {
                records: { '7': RESOLVED_RECORD },
                missing: ['8'],
                errors: {
                    '9': { code: 'unreadable_secret', message: 'secret cannot be read', details: { keys: ['x'] } },
                },
            })
        )

        await expect(client().resolve(1, ['7', '8', '9'])).resolves.toEqual({
            ok: true,
            records: { '7': RESOLVED_RECORD },
            missing: ['8'],
            errors: { '9': { code: 'unreadable_secret' } },
        })
    })

    it('accepts a mirrored row asked for by its UUID', async () => {
        const uuid = RESOLVED_RECORD.record.id
        mockInternalFetch.mockResolvedValue(
            jsonResponse(200, { records: { [uuid]: RESOLVED_RECORD }, missing: [], errors: {} })
        )

        await expect(client().resolve(1, [uuid])).resolves.toMatchObject({ ok: true, records: { [uuid]: {} } })
    })

    it.each<[string, readonly string[], unknown, string]>([
        ['an empty answer for a requested ref', ['7'], { records: {}, missing: [], errors: {} }, 'incomplete'],
        [
            'a ref in two buckets',
            ['7'],
            { records: { '7': RESOLVED_RECORD }, missing: ['7'], errors: {} },
            'incomplete',
        ],
        ['a ref that was not requested', ['7'], { records: {}, missing: ['7', '8'], errors: {} }, 'unexpected_ref'],
        [
            'a record of another team',
            ['7'],
            {
                records: { '7': { ...RESOLVED_RECORD, record: { ...RESOLVED_RECORD.record, team_id: 2 } } },
                missing: [],
                errors: {},
            },
            'wrong_team',
        ],
        ['a record of another row', ['8'], { records: { '8': RESOLVED_RECORD }, missing: [], errors: {} }, 'wrong_ref'],
        [
            'a reference that disagrees with the ids',
            ['8'],
            {
                records: { '8': { ...RESOLVED_RECORD, record: { ...RESOLVED_RECORD.record, reference: '8' } } },
                missing: [],
                errors: {},
            },
            'wrong_ref',
        ],
        [
            'a legacy id that is not a number',
            ['7'],
            {
                records: {
                    '7': { ...RESOLVED_RECORD, record: { ...RESOLVED_RECORD.record, legacy_id: { toString: null } } },
                },
                missing: [],
                errors: {},
            },
            'wrong_ref',
        ],
        [
            'an id that is not a UUID',
            ['7'],
            {
                records: { '7': { ...RESOLVED_RECORD, record: { ...RESOLVED_RECORD.record, id: '7' } } },
                missing: [],
                errors: {},
            },
            'wrong_ref',
        ],
        ['a body with the wrong shape', ['7'], { records: [] }, 'bad_shape'],
        [
            'a config that is not an object',
            ['7'],
            {
                records: { '7': { ...RESOLVED_RECORD, record: { ...RESOLVED_RECORD.record, config: 'x' } } },
                missing: [],
                errors: {},
            },
            'bad_shape',
        ],
        [
            'a version that is not an integer',
            ['7'],
            {
                records: { '7': { ...RESOLVED_RECORD, record: { ...RESOLVED_RECORD.record, version: '3' } } },
                missing: [],
                errors: {},
            },
            'bad_shape',
        ],
        [
            'an expiry that is not a string',
            ['7'],
            { records: { '7': { ...RESOLVED_RECORD, expires_at: 5 } }, missing: [], errors: {} },
            'bad_shape',
        ],
        [
            'a record that has no credentials',
            ['7'],
            { records: { '7': { record: RESOLVED_RECORD.record } }, missing: [], errors: {} },
            'bad_shape',
        ],
    ])('rejects a success with %s', async (_name, refs, body, code) => {
        mockInternalFetch.mockResolvedValue(jsonResponse(200, body))

        await expect(client().resolve(1, refs)).resolves.toEqual({
            ok: false,
            error: { kind: 'bad_response', status: 200, code },
        })
    })

    it.each<[string, number, unknown, CredentialsServiceErrorKind, string | null]>([
        [
            'a rejected token',
            401,
            { error: { code: 'unauthorized', message: 'Unauthorized' } },
            'unauthorized',
            'unauthorized',
        ],
        ['a forbidden op', 403, { error: { code: 'forbidden_op', message: 'no' } }, 'forbidden', 'forbidden_op'],
        ['a forbidden kind', 403, { error: { code: 'forbidden_kind', message: 'no' } }, 'forbidden', 'forbidden_kind'],
        ['a forbidden ref', 403, { error: { code: 'forbidden_ref', message: 'no' } }, 'forbidden', 'forbidden_ref'],
        ['not found', 404, { error: { code: 'not_found', message: 'no' } }, 'not_found', 'not_found'],
        ['a conflict', 409, { error: { code: 'conflict', message: 'no' } }, 'conflict', 'conflict'],
        [
            'a version mismatch',
            412,
            { error: { code: 'version_mismatch', message: 'no' } },
            'conflict',
            'version_mismatch',
        ],
        ['a validation error', 400, { error: { code: 'validation', message: 'no' } }, 'invalid_request', 'validation'],
        ['a body too large', 413, { error: { code: 'validation', message: 'no' } }, 'invalid_request', 'validation'],
        [
            'an unprocessable row',
            422,
            { error: { code: 'unsupported_auth_type', message: 'no' } },
            'invalid_request',
            'unsupported_auth_type',
        ],
        ['a rate limit', 429, {}, 'rate_limited', null],
        [
            'an internal error',
            500,
            { error: { code: 'internal', message: 'internal error' } },
            'unavailable',
            'internal',
        ],
        ['a KMS outage', 503, { error: { code: 'kms_unavailable', message: 'no' } }, 'unavailable', 'kms_unavailable'],
        ['a gateway timeout', 504, {}, 'unavailable', null],
        ['an unexpected status', 418, {}, 'unexpected_status', null],
        ['a code that is not a label', 403, { error: { code: 'Forbidden <script>' } }, 'forbidden', null],
        ['a code the service never sends', 403, { error: { code: 'sk_live_fake' } }, 'forbidden', null],
    ])('maps %s to a typed error', async (_name, status, body, kind, code) => {
        mockInternalFetch.mockResolvedValue(jsonResponse(status, body))

        await expect(client().resolve(1, ['1'])).resolves.toEqual({ ok: false, error: { kind, status, code } })
    })

    it.each<[string, FetchResponse, CredentialsServiceErrorKind, number | null, string | null]>([
        [
            'an error status without a JSON body',
            textResponse(502, '<html>bad gateway</html>'),
            'unavailable',
            502,
            null,
        ],
        ['a success without a JSON body', textResponse(200, 'not json'), 'bad_response', 200, 'not_json'],
        [
            'a success body past the byte cap',
            failingBodyResponse(200, 'ResponseTooLargeError'),
            'response_too_large',
            200,
            null,
        ],
        [
            'an error body past the byte cap',
            failingBodyResponse(500, 'ResponseTooLargeError'),
            'response_too_large',
            500,
            null,
        ],
        ['a body read aborted by the fetch timeout', failingBodyResponse(200, 'AbortError'), 'timeout', null, null],
    ])('maps %s to a typed error', async (_name, response, kind, status, code) => {
        mockInternalFetch.mockResolvedValue(response)

        await expect(client().resolve(1, ['1'])).resolves.toEqual({
            ok: false,
            error: { kind, status, code },
        })
    })

    it.each([
        [
            'a refused connection',
            Object.assign(new Error('connect ECONNREFUSED'), { code: 'ECONNREFUSED' }),
            'network_error',
        ],
        [
            'an abort from the fetch timeout',
            Object.assign(new Error('The operation was aborted'), { name: 'TimeoutError' }),
            'timeout',
        ],
    ])('maps %s to a typed error', async (_name, error, kind) => {
        mockInternalFetch.mockRejectedValue(error)

        await expect(client().resolve(1, ['1'])).resolves.toEqual({
            ok: false,
            error: { kind, status: null, code: null },
        })
    })

    it.each<[string, () => Promise<FetchResponse>]>([
        ['no headers arrive', () => new Promise(() => undefined)],
        [
            'the body stalls after the headers',
            () => Promise.resolve({ ...jsonResponse(200, {}), json: () => new Promise(() => undefined) }),
        ],
    ])('times out after the request timeout when %s', async (_name, answer) => {
        // The key file read is real I/O, so it finishes before the clock is faked.
        const instance = client()
        await instance.resolve(1, ['1'])
        jest.useFakeTimers({ doNotFake: ['nextTick', 'setImmediate'] })
        mockInternalFetch.mockImplementation(answer)

        let settled: unknown = undefined
        const call = instance.resolve(1, ['1']).then((result) => (settled = result))
        await jest.advanceTimersByTimeAsync(CREDENTIALS_SERVICE_REQUEST_TIMEOUT_MS - 1)
        expect(settled).toBeUndefined()

        await jest.advanceTimersByTimeAsync(1)
        await call
        expect(settled).toEqual({ ok: false, error: { kind: 'timeout', status: null, code: null } })
    })

    it.each([
        ['no URL', { url: '' }],
        ['no key path', { keyPath: '' }],
    ])('is not configured with %s and sends nothing', async (_name, overrides) => {
        const instance = client(overrides)

        expect(instance.isConfigured()).toBe(false)
        await expect(instance.resolve(1, ['1'])).resolves.toEqual({
            ok: false,
            error: { kind: 'not_configured', status: null, code: null },
        })
        expect(mockInternalFetch).not.toHaveBeenCalled()
    })

    it.each<[string, boolean, boolean]>([
        ['https://credentials-service.example.com', true, true],
        ['https://credentials-service.example.com', false, true],
        ['http://credentials-service.credentials.svc.cluster.local:8080', true, true],
        ['http://CREDENTIALS-SERVICE.credentials.SVC.CLUSTER.LOCAL', true, true],
        ['http://credentials-service.example.com', true, false],
        ['http://svc.cluster.local.example.com', true, false],
        ['http://credentials-service.svc.cluster.local.', true, false],
        ['http://10.0.0.5:8080', true, false],
        ['http://localhost:8080', true, false],
        ['http://localhost:8080', false, true],
        ['ftp://credentials-service.credentials.svc.cluster.local', true, false],
        ['not a url', false, false],
        ['https://credentials-service.example.com/?x=1', true, false],
        ['https://credentials-service.example.com/#part', true, false],
        ['https://user:pass@credentials-service.example.com', true, false],
    ])('allows the service URL %s in production=%s: %s', (url, production, allowed) => {
        expect(isAllowedServiceUrl(url, production)).toBe(allowed)
    })

    it('refuses a plain HTTP URL outside the cluster in production and sends nothing', async () => {
        const instance = new CredentialsServiceClient(
            {
                CREDENTIALS_SERVICE_URL: 'http://credentials-service.example.com',
                CREDENTIALS_SERVICE_INTEGRATIONS_SIGNING_KEY_PATH: keyPath,
            },
            'cdp',
            true
        )

        expect(instance.isConfigured()).toBe(false)
        await expect(instance.resolve(1, ['1'])).resolves.toEqual({
            ok: false,
            error: { kind: 'not_configured', status: null, code: 'insecure_url' },
        })
        expect(mockInternalFetch).not.toHaveBeenCalled()
    })

    it.each([
        ['a missing key file', () => join(keyDir, 'absent.pem'), 'unreadable'],
        [
            'a file that is not a key',
            () => {
                const path = join(keyDir, 'garbage.pem')
                writeFileSync(path, 'not a key')
                return path
            },
            'unreadable',
        ],
        [
            'a key that is not Ed25519',
            () => {
                const path = join(keyDir, 'ec.pem')
                const { privateKey } = generateKeyPairSync('ec', { namedCurve: 'P-256' })
                writeFileSync(path, privateKey.export({ type: 'pkcs8', format: 'pem' }))
                return path
            },
            'not_ed25519',
        ],
    ])('is not configured with %s and sends nothing', async (_name, makePath, code) => {
        const instance = client({ keyPath: makePath() })

        await expect(instance.resolve(1, ['1'])).resolves.toEqual({
            ok: false,
            error: { kind: 'not_configured', status: null, code },
        })
        expect(mockInternalFetch).not.toHaveBeenCalled()
    })

    it('reads the key file again after a failed read once the retry interval has passed', async () => {
        const path = join(keyDir, 'late-mount.pem')
        const now = Date.now()
        const clock = jest.spyOn(Date, 'now').mockReturnValue(now)
        const instance = client({ keyPath: path })
        await expect(instance.resolve(1, ['1'])).resolves.toMatchObject({ ok: false })

        writeFileSync(path, privateKeyPem)
        clock.mockReturnValue(now + CREDENTIALS_SERVICE_KEY_RETRY_MS - 1)
        await expect(instance.resolve(1, ['1'])).resolves.toMatchObject({ ok: false })
        expect(mockInternalFetch).not.toHaveBeenCalled()

        clock.mockReturnValue(now + CREDENTIALS_SERVICE_KEY_RETRY_MS + 1)
        await expect(instance.resolve(1, ['1'])).resolves.toMatchObject({ ok: true })
        expect(mockInternalFetch).toHaveBeenCalledTimes(1)
    })

    it('keeps a key that loaded when the file changes', async () => {
        const path = join(keyDir, 'rotating.pem')
        writeFileSync(path, privateKeyPem)
        const instance = client({ keyPath: path })
        await instance.resolve(1, ['1'])

        writeFileSync(path, 'not a key')
        await expect(instance.resolve(1, ['1'])).resolves.toMatchObject({ ok: true })
        expect(mockInternalFetch).toHaveBeenCalledTimes(2)
    })

    it.each<[string, () => void]>([
        [
            'a success',
            () =>
                mockInternalFetch.mockResolvedValue(
                    jsonResponse(200, { records: { '7': RESOLVED_RECORD }, missing: [], errors: {} })
                ),
        ],
        [
            'a forbidden answer',
            () =>
                mockInternalFetch.mockResolvedValue(
                    jsonResponse(403, { error: { code: 'forbidden_kind', message: 'no' } })
                ),
        ],
        ['a network error', () => mockInternalFetch.mockRejectedValue(new Error('socket hang up'))],
    ])('never logs a token, a key or a secret after %s', async (_name, arrange) => {
        arrange()
        const loggers = [logger.debug, logger.info, logger.warn, logger.error].map((method) => method as jest.Mock)

        await client().resolve(1, ['7'])

        const logged = JSON.stringify(loggers.flatMap((method) => method.mock.calls))
        expect(logged).not.toContain(sentToken())
        expect(logged).not.toContain(sentToken().split('.')[2])
        expect(logged).not.toContain('PRIVATE KEY')
        expect(logged).not.toContain(privateKeyPem.split('\n')[1])
        expect(logged).not.toContain('xoxb-fake-access-token')
    })
})
