import { jwtType } from './jwt-header'

// Matches `WORKLOAD_ACCESS_TOKEN_TYPE` in `posthog/auth.py`.
const WORKLOAD_ACCESS_TOKEN_TYPE = 'posthog-workload+jwt'

export function isWorkloadAccessToken(token: string): boolean {
    return jwtType(token) === WORKLOAD_ACCESS_TOKEN_TYPE
}
