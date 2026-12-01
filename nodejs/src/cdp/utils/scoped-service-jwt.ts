import jwt from 'jsonwebtoken'

import { JWT, PosthogJwtAudience, makeOptionalJwt } from './jwt-utils'

const DEFAULT_TTL_SECONDS = 5 * 60

const CLOCK_TOLERANCE_SECONDS = 30

export class ScopedServiceJwt {
    private jwt: JWT | null
    private audience: PosthogJwtAudience
    private defaultTtlSeconds: number

    constructor(audience: PosthogJwtAudience, commaSeparatedKeys: string, defaultTtlSeconds = DEFAULT_TTL_SECONDS) {
        this.jwt = makeOptionalJwt(commaSeparatedKeys || '')
        this.audience = audience
        this.defaultTtlSeconds = defaultTtlSeconds
    }

    get enabled(): boolean {
        return this.jwt !== null
    }

    mint(claims: object, ttlSeconds?: number): string {
        if (!this.jwt) {
            throw new Error(`Cannot mint service token for ${this.audience}: no signing key configured`)
        }
        return this.jwt.sign(claims, this.audience, { expiresIn: ttlSeconds ?? this.defaultTtlSeconds })
    }

    verify(token: string): jwt.JwtPayload {
        if (!this.jwt) {
            throw new Error(`Cannot verify service token for ${this.audience}: no signing key configured`)
        }
        return this.jwt.verify(token, this.audience, {
            algorithms: ['HS256'],
            clockTolerance: CLOCK_TOLERANCE_SECONDS,
        }) as jwt.JwtPayload
    }
}
