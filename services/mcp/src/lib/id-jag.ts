import { jwtType } from './jwt-header'

// RFC 9068 `typ` for OAuth 2.0 access tokens. ID-JAG access tokens
// (`posthog.api.id_jag`) are issued with this header so the resource server
// can distinguish them from sharing/export JWTs.
const ID_JAG_ACCESS_TOKEN_TYPE = 'at+jwt'

export function isIdJagAccessToken(token: string): boolean {
    return jwtType(token) === ID_JAG_ACCESS_TOKEN_TYPE
}
