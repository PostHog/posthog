import express from 'ultimate-express'

import { ModifiedRequest } from '~/common/api/router'

import { ScopedServiceJwt } from './scoped-service-jwt'

// Shared gate for the per-call scoped JWTs Django mints: verifies the
// token and requires its claims to match the URL's team + workflow, so a leaked token can't
// touch another team or flow. Routes scoped tighter than a workflow (batch cancel) pass the
// narrower claims via extraClaims and every one must match too; a route without a workflow
// in its path (step resume) pins the job through extraClaims instead. Writes the 401 itself
// and returns false on any mismatch.
export function verifyScopedWorkflowJwt(
    jwt: ScopedServiceJwt,
    req: ModifiedRequest,
    res: express.Response,
    label: string,
    extraClaims?: Record<string, string | undefined>
): boolean {
    if (!scopedWorkflowJwtMatches(jwt, req, extraClaims)) {
        res.status(401).json({ error: `Unauthorized: Invalid ${label} token` })
        return false
    }
    return true
}

export function scopedWorkflowJwtMatches(
    jwt: ScopedServiceJwt,
    req: ModifiedRequest,
    extraClaims?: Record<string, string | undefined>
): boolean {
    const { team_id, id } = req.params
    const authHeader = req.headers['authorization']
    const token = typeof authHeader === 'string' && authHeader.startsWith('Bearer ') ? authHeader.slice(7) : undefined
    let claims: Record<string, unknown> | undefined
    try {
        claims = token ? (jwt.verify(token) as typeof claims) : undefined
    } catch {
        claims = undefined
    }
    const extrasMatch = !extraClaims || Object.entries(extraClaims).every(([key, value]) => claims?.[key] === value)
    const flowMatches = id === undefined || claims?.hog_flow_id === id
    return !!claims && claims.team_id === parseInt(team_id) && flowMatches && extrasMatch
}
