import { createHmac } from 'crypto'

import { JWT, PosthogJwtAudience } from '~/cdp/utils/jwt-utils'
import { NextFunction, Request, Response } from '~/common/api/http'

import {
    RecordingApiAuthOptions,
    assertRecordingApiAuthConfigured,
    assertRecordingApiRoleAuthConfigured,
    createRecordingApiAuthMiddleware,
    internalApiAuthExcludedPathPrefixes,
} from './auth'

describe('createRecordingApiAuthMiddleware', () => {
    const JWT_SECRET = 'recording-api-secret-key'

    const mintToken = (
        claims: { team_id: number; op: string },
        secret = JWT_SECRET,
        expiresIn: string | number = '5m'
    ) => new JWT(secret).sign(claims, PosthogJwtAudience.RECORDING_API, { expiresIn })

    const mockResponse = () => {
        const res = { locals: {} } as Response
        res.status = jest.fn().mockReturnValue(res)
        res.json = jest.fn().mockReturnValue(res)
        return res
    }

    // Mirrors what the middleware actually receives: it is mounted on the '/api/projects' prefix, so
    // ultimate-express strips the mount from req.path and exposes no req.params, leaving originalUrl
    // as the only source of team_id.
    const mockRequest = (teamIdSegment: string, headers: Record<string, string> = {}, route = 'block') =>
        ({
            headers,
            originalUrl: `/api/projects/${teamIdSegment}/recordings/abc/${route}`,
            path: `/${teamIdSegment}/recordings/abc/${route}`,
            method: 'GET',
        }) as unknown as Request

    const run = (opts: Partial<RecordingApiAuthOptions>, req: Request) => {
        const middleware = createRecordingApiAuthMiddleware({
            jwtSecret: JWT_SECRET,
            op: 'read',
            ...opts,
        })
        const res = mockResponse()
        const next = jest.fn() as NextFunction
        middleware(req, res, next)
        return { res, next }
    }

    const bearer = (token: string) => ({ authorization: `Bearer ${token}` })

    // ',' is truthy but yields zero keys, so it must disable JWT rather than build a verifier that throws.
    it.each([[''], [',']])('skips authorization when jwt secret %p has no keys (local dev)', (jwtSecret) => {
        const { res, next } = run({ jwtSecret }, mockRequest('123'))
        expect(next).toHaveBeenCalled()
        expect(res.status).not.toHaveBeenCalled()
    })

    it('allows a valid read token whose team matches the path', () => {
        const { res, next } = run({ op: 'read' }, mockRequest('123', bearer(mintToken({ team_id: 123, op: 'read' }))))
        expect(next).toHaveBeenCalled()
        expect(res.status).not.toHaveBeenCalled()
    })

    it('allows a valid delete token on the delete route', () => {
        const { res, next } = run(
            { op: 'delete' },
            mockRequest('123', bearer(mintToken({ team_id: 123, op: 'delete' })))
        )
        expect(next).toHaveBeenCalled()
        expect(res.status).not.toHaveBeenCalled()
    })

    it('rejects a token scoped to a different team (IDOR guard)', () => {
        const { res, next } = run({ op: 'read' }, mockRequest('123', bearer(mintToken({ team_id: 456, op: 'read' }))))
        expect(next).not.toHaveBeenCalled()
        expect(res.status).toHaveBeenCalledWith(403)
    })

    // A non-canonical segment must never authorize, because the route handler is free to parse it
    // differently than this middleware does. Each case is paired with the team_id it would coerce to,
    // so a lenient Number() parse here would wrongly match the token and let the request through.
    it.each([
        ['0123', 123],
        ['1e3', 1000],
        ['0x10', 16],
        ['+123', 123],
        ['123.0', 123],
    ])('rejects non-canonical team segment %p even though it coerces to %p', (segment, coercedTeamId) => {
        const { res, next } = run(
            { op: 'read' },
            mockRequest(segment, bearer(mintToken({ team_id: coercedTeamId as number, op: 'read' })))
        )
        expect(next).not.toHaveBeenCalled()
        expect(res.status).toHaveBeenCalledWith(403)
    })

    it('rejects a read token on the delete route', () => {
        const { res, next } = run({ op: 'delete' }, mockRequest('123', bearer(mintToken({ team_id: 123, op: 'read' }))))
        expect(next).not.toHaveBeenCalled()
        expect(res.status).toHaveBeenCalledWith(403)
    })

    it('rejects a delete token on a read route', () => {
        const { res, next } = run({ op: 'read' }, mockRequest('123', bearer(mintToken({ team_id: 123, op: 'delete' }))))
        expect(next).not.toHaveBeenCalled()
        expect(res.status).toHaveBeenCalledWith(403)
    })

    it.each([
        ['no token', {}],
        ['garbage token', bearer('not-a-jwt')],
        ['token signed with an unknown key', bearer(mintToken({ team_id: 123, op: 'read' }, 'attacker-key'))],
        ['expired token', bearer(mintToken({ team_id: 123, op: 'read' }, JWT_SECRET, -60))],
    ])('rejects request with %s (401)', (_, headers) => {
        const { res, next } = run({ op: 'read' }, mockRequest('123', headers))
        expect(next).not.toHaveBeenCalled()
        expect(res.status).toHaveBeenCalledWith(401)
    })

    it('rejects a token for the wrong audience', () => {
        const wrongAud = new JWT(JWT_SECRET).sign(
            { team_id: 123, op: 'read' },
            PosthogJwtAudience.SUBSCRIPTION_PREFERENCES,
            { expiresIn: '5m' }
        )
        const { res, next } = run({ op: 'read' }, mockRequest('123', bearer(wrongAud)))
        expect(next).not.toHaveBeenCalled()
        expect(res.status).toHaveBeenCalledWith(401)
    })

    describe('key rotation (new_key,old_key)', () => {
        it('verifies a token minted under the new (signing) key while both keys are configured', () => {
            const newToken = mintToken({ team_id: 123, op: 'read' }, 'new-key')
            const { res, next } = run(
                { jwtSecret: 'new-key,old-key', op: 'read' },
                mockRequest('123', bearer(newToken))
            )
            expect(next).toHaveBeenCalled()
            expect(res.status).not.toHaveBeenCalled()
        })

        it('verifies a token minted under the old key while both keys are configured', () => {
            const oldToken = mintToken({ team_id: 123, op: 'read' }, 'old-key')
            const { res, next } = run(
                { jwtSecret: 'new-key,old-key', op: 'read' },
                mockRequest('123', bearer(oldToken))
            )
            expect(next).toHaveBeenCalled()
            expect(res.status).not.toHaveBeenCalled()
        })

        it('rejects a token signed by a key outside the configured set', () => {
            const rogue = mintToken({ team_id: 123, op: 'read' }, 'rogue-key')
            const { res, next } = run({ jwtSecret: 'new-key,old-key', op: 'read' }, mockRequest('123', bearer(rogue)))
            expect(next).not.toHaveBeenCalled()
            expect(res.status).toHaveBeenCalledWith(401)
        })

        it('rejects a token minted under a retired key once it is dropped', () => {
            const oldToken = mintToken({ team_id: 123, op: 'read' }, 'old-key')
            const { res, next } = run({ jwtSecret: 'new-key', op: 'read' }, mockRequest('123', bearer(oldToken)))
            expect(next).not.toHaveBeenCalled()
            expect(res.status).toHaveBeenCalledWith(401)
        })
    })

    describe('cross-language contract (must match the Python minter)', () => {
        it('audience enum value is the shared literal', () => {
            // Pinned to the same string as posthog/jwt.py PosthogJwtAudience.RECORDING_API.
            expect(PosthogJwtAudience.RECORDING_API).toBe('posthog:recording_api')
        })

        it('accepts a token built with the raw audience literal and the claim names Python emits', () => {
            // Sign with the literal audience (not the enum) and the exact claim names the Python helper
            // produces, so a drift in the Node enum value or the claims the middleware reads breaks this.
            const token = new JWT(JWT_SECRET).sign(
                { team_id: 123, op: 'read' },
                'posthog:recording_api' as PosthogJwtAudience,
                {
                    expiresIn: '5m',
                }
            )
            const { res, next } = run({ op: 'read' }, mockRequest('123', bearer(token)))
            expect(next).toHaveBeenCalled()
            expect(res.status).not.toHaveBeenCalled()
        })
    })

    describe('staff read tokens', () => {
        const STAFF_SECRET = 'recording-api-staff-key'
        const staffClaims = { team_id: 123, op: 'read', actor: 'staff@example.com', reason: 'ticket 1' }
        const nowSeconds = Math.floor(Date.now() / 1000)
        // jsonwebtoken's sign replaces iat 0 with now, so this case signs the token by hand.
        const signRaw = (payload: Record<string, unknown>): string => {
            const encode = (part: object): string => Buffer.from(JSON.stringify(part)).toString('base64url')
            const unsigned = `${encode({ alg: 'HS256', typ: 'JWT' })}.${encode(payload)}`
            return `${unsigned}.${createHmac('sha256', STAFF_SECRET).update(unsigned).digest('base64url')}`
        }
        const mintStaffToken = (
            claims: Record<string, unknown> = staffClaims,
            { secret = STAFF_SECRET, expiresIn = '15m' as string | number, noTimestamp = false } = {}
        ) => new JWT(secret).sign(claims, PosthogJwtAudience.RECORDING_API_STAFF, { expiresIn, noTimestamp })

        it.each([
            ['a staff token on a read route', 'read', '123', mintStaffToken(), 'allowed'],
            ['a staff token on a delete route', 'delete', '123', mintStaffToken(), 401],
            ['a staff token for another team', 'read', '456', mintStaffToken(), 403],
            ['a staff token without a reason', 'read', '123', mintStaffToken({ ...staffClaims, reason: ' ' }), 403],
            [
                'a staff token without an actor',
                'read',
                '123',
                mintStaffToken({ ...staffClaims, actor: undefined }),
                403,
            ],
            [
                'a staff token whose op is not read',
                'read',
                '123',
                mintStaffToken({ ...staffClaims, op: 'delete' }),
                403,
            ],
            [
                'a staff token minted over 15 minutes ago, whatever its exp',
                'read',
                '123',
                mintStaffToken({ ...staffClaims, iat: nowSeconds - 16 * 60 }, { expiresIn: '1d' }),
                401,
            ],
            ['a staff token without iat', 'read', '123', mintStaffToken(staffClaims, { noTimestamp: true }), 401],
            [
                'a staff token issued at the epoch, whatever its exp',
                'read',
                '123',
                signRaw({
                    ...staffClaims,
                    aud: PosthogJwtAudience.RECORDING_API_STAFF,
                    iat: 0,
                    exp: nowSeconds + 86400,
                }),
                403,
            ],
            ['a malformed token', 'read', '123', 'eyJ0eXAiOiJKV1QiLCJhbGciOiJIUzI1NiJ9.bm90IGpzb24.sig', 401],
            ['an expired staff token', 'read', '123', mintStaffToken(staffClaims, { expiresIn: -60 }), 401],
            [
                'a staff token signed with the service key',
                'read',
                '123',
                mintStaffToken(staffClaims, { secret: JWT_SECRET }),
                401,
            ],
            [
                'a delete token signed with the staff key',
                'delete',
                '123',
                mintToken({ team_id: 123, op: 'delete' }, STAFF_SECRET),
                401,
            ],
        ] as const)('handles %s', (_, op, teamId, token, expected) => {
            const { res, next } = run(
                { op, staffJwtSecret: STAFF_SECRET },
                mockRequest(teamId, bearer(token), 'blocks/v1.abc')
            )
            if (expected === 'allowed') {
                expect(next).toHaveBeenCalled()
                expect(res.status).not.toHaveBeenCalled()
            } else {
                expect(next).not.toHaveBeenCalled()
                expect(res.status).toHaveBeenCalledWith(expected)
            }
        })

        it('refuses staff tokens when no staff key is configured', () => {
            const { res, next } = run({ op: 'read' }, mockRequest('123', bearer(mintStaffToken())))
            expect(next).not.toHaveBeenCalled()
            expect(res.status).toHaveBeenCalledWith(401)
        })

        it('audience enum value matches the Python minter', () => {
            expect(PosthogJwtAudience.RECORDING_API_STAFF).toBe('posthog:recording_api:staff')
        })
    })
})

describe('deployed signing keys', () => {
    const base = { isProd: true, blocksJwtSecret: 'b', jwtSecret: 'k' }

    it.each([
        ['public', { blocksJwtSecret: 'dev-recording-api-blocks-jwt-secret' }, /dev RECORDING_API_BLOCKS_JWT_SECRET/],
        ['all', { blocksJwtSecret: 'new,dev-recording-api-blocks-jwt-secret' }, /dev RECORDING_API_BLOCKS_JWT_SECRET/],
        ['internal', { jwtSecret: 'dev-recording-api-jwt-secret' }, /dev RECORDING_API_JWT_SECRET/],
        ['internal', { staffJwtSecret: 'dev-recording-api-staff-jwt-secret' }, /dev RECORDING_API_STAFF_JWT_SECRET/],
        ['internal', { staffJwtSecret: 's'.repeat(31) }, /STAFF_JWT_SECRET keys must be at least 32 bytes/],
        [
            'internal',
            { jwtSecret: 'k'.repeat(32), staffJwtSecret: `${'s'.repeat(32)},${'k'.repeat(32)}` },
            /must not share a key/,
        ],
        ['public', { blocksJwtSecret: 'b'.repeat(32), staffJwtSecret: 'b'.repeat(32) }, /must not share a key/],
        ['public', { blocksJwtSecret: 'x'.repeat(31) }, /at least 32 bytes/],
        ['all', { blocksJwtSecret: `${'x'.repeat(32)},short` }, /at least 32 bytes/],
    ] as const)('refuses a deployed %s process holding a dev or short key', (role, secrets, error) => {
        expect(() => assertRecordingApiRoleAuthConfigured({ ...base, ...secrets, role, deployed: true })).toThrow(error)
    })

    it('refuses a staff key shared with the service key on a self-hosted production process', () => {
        expect(() =>
            assertRecordingApiRoleAuthConfigured({
                ...base,
                role: 'internal',
                deployed: false,
                jwtSecret: 'k'.repeat(32),
                staffJwtSecret: 'k'.repeat(32),
            })
        ).toThrow(/must not share a key/)
    })

    // The local and E2E containers run the production image with the dev keys.
    it('starts a production-image process that is not deployed with the dev keys', () => {
        expect(() =>
            assertRecordingApiRoleAuthConfigured({
                ...base,
                role: 'all',
                deployed: false,
                blocksJwtSecret: 'dev-recording-api-blocks-jwt-secret',
                jwtSecret: 'dev-recording-api-jwt-secret',
            })
        ).not.toThrow()
    })
})

describe('assertRecordingApiAuthConfigured', () => {
    const base = { isProd: true, jwtSecret: '' }

    it('throws in production when no JWT secret is configured', () => {
        expect(() => assertRecordingApiAuthConfigured(base)).toThrow(/no auth configured in production/)
    })

    it('throws in production when the only key is a malformed comma-only value', () => {
        expect(() => assertRecordingApiAuthConfigured({ ...base, jwtSecret: ',' })).toThrow()
    })

    it('passes in production with a JWT secret', () => {
        expect(() => assertRecordingApiAuthConfigured({ ...base, jwtSecret: 'k' })).not.toThrow()
    })

    it('passes outside production even with nothing configured (local dev)', () => {
        expect(() => assertRecordingApiAuthConfigured({ ...base, isProd: false })).not.toThrow()
    })

    it.each([
        ['public', '', 'k', /RECORDING_API_BLOCKS_JWT_SECRET/],
        ['all', '', 'k', /RECORDING_API_BLOCKS_JWT_SECRET/],
        ['all', 'b', '', /no auth configured in production/],
        ['internal', '', '', /no auth configured in production/],
    ] as const)(
        'refuses to start a %s process without the secrets it serves',
        (role, blocksJwtSecret, jwtSecret, error) => {
            expect(() => assertRecordingApiRoleAuthConfigured({ ...base, role, blocksJwtSecret, jwtSecret })).toThrow(
                error
            )
        }
    )

    it.each([
        ['public', 'b', ''],
        ['all', 'b', 'k'],
        ['internal', '', 'k'],
    ] as const)('starts a %s process holding only the secrets it serves', (role, blocksJwtSecret, jwtSecret) => {
        expect(() => assertRecordingApiRoleAuthConfigured({ ...base, role, blocksJwtSecret, jwtSecret })).not.toThrow()
    })

    it.each([
        ['internal', false],
        ['public', true],
        ['all', true],
    ] as const)('a %s process exempts the browser route from the shared secret: %s', (role, exempt) => {
        expect(internalApiAuthExcludedPathPrefixes(role).includes('/replay-blocks/')).toBe(exempt)
    })
})
