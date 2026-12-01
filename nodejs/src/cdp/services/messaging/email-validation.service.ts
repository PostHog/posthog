import { MxRecord } from 'node:dns'
import { Resolver } from 'node:dns/promises'
import { domainToASCII } from 'node:url'
import { Counter } from 'prom-client'

import { HogFlowAction } from '~/cdp/schema/hogflow'
import { RedisV2 } from '~/common/redis/redis-v2'
import { checkOobDomain } from '~/common/utils/oob-domains'

import { CyclotronJobInvocationHogFunction } from '../../types'

const cdpEmailMxValidationTotal = new Counter({
    name: 'cdp_email_mx_validation_total',
    help: 'Pre-send email validation outcomes. `invalid_syntax`/`invalid_domain` are predicted hard bounces; `transient_error` means DNS was unreliable so we allowed the send (fail-open); `hit_*` are cache hits.',
    labelNames: ['result'],
})

const cdpEmailMxSkippedTotal = new Counter({
    name: 'cdp_email_mx_skipped_total',
    help: 'Sends skipped by pre-send email validation as predicted hard bounces, per team.',
    labelNames: ['team_id', 'reason'],
})

const EMAIL_SYNTAX_RE = /^[^\s@]+@[^\s@]+\.[^\s@]+$/

const POSITIVE_TTL_MS = 24 * 60 * 60 * 1000
const NEGATIVE_TTL_MS = 6 * 60 * 60 * 1000

const TRANSIENT_BACKOFF_MS = 60 * 1000

const DNS_TIMEOUT_MS = 3000
const DNS_TRIES = 1

export const MAX_LOCAL_CACHE_DOMAINS = 100_000

const VALKEY_KEY_PREFIX = '@posthog/ses/email-mx/'

type CacheEntry = { deliverable: boolean; transient?: boolean; expiresAt: number }

type ResolveOutcome = 'has' | 'none' | 'transient'

function classifyDnsError(error: unknown): 'none' | 'transient' {
    const code = (error as NodeJS.ErrnoException | undefined)?.code
    if (code === 'ENOTFOUND' || code === 'ENODATA' || code === 'NOTFOUND' || code === 'NODATA') {
        return 'none'
    }
    return 'transient'
}

export class EmailValidationService {
    private readonly resolver: Resolver
    private readonly localCache = new Map<string, CacheEntry>()
    private readonly inFlight = new Map<string, Promise<boolean>>()

    constructor(private valkey: RedisV2 | null) {
        this.resolver = new Resolver({ timeout: DNS_TIMEOUT_MS, tries: DNS_TRIES })
    }

    public async getSkipReason(
        invocation: CyclotronJobInvocationHogFunction,
        action: HogFlowAction
    ): Promise<string | null> {
        if (action.type !== 'function_email') {
            return null
        }

        const rawEmail = invocation.state.globals.inputs?.email?.to?.email
        if (typeof rawEmail !== 'string' || rawEmail.trim().length === 0) {
            return null
        }
        return this.getRecipientSkipReason(invocation.teamId, rawEmail)
    }

    public async getRecipientSkipReason(teamId: number, rawEmail: string): Promise<string | null> {
        const email = rawEmail.trim()

        if (!EMAIL_SYNTAX_RE.test(email)) {
            cdpEmailMxValidationTotal.inc({ result: 'invalid_syntax' })
            return this.skip(
                teamId,
                'invalid_syntax',
                `Skipping send: "${email}" is not a valid email address, so it would hard bounce.`
            )
        }

        const rawDomain = email.slice(email.lastIndexOf('@') + 1)
        const domain = domainToASCII(rawDomain) || rawDomain.toLowerCase()
        if (checkOobDomain(domain, 'node_email_validation', { teamId }) !== null) {
            return this.skip(
                teamId,
                'blocked_domain',
                `Skipping send: PostHog doesn't deliver to the domain "${domain}".`
            )
        }

        const deliverable = await this.resolveDeliverability(domain)
        if (!deliverable) {
            return this.skip(
                teamId,
                'invalid_domain',
                `Skipping send: the domain "${domain}" has no reachable mail servers, so this message would hard bounce.`
            )
        }
        return null
    }

    private skip(
        teamId: number,
        reason: 'invalid_syntax' | 'invalid_domain' | 'blocked_domain',
        message: string
    ): string {
        cdpEmailMxSkippedTotal.inc({ team_id: String(teamId), reason })
        return message
    }

    private async resolveDeliverability(domain: string): Promise<boolean> {
        const local = this.localCache.get(domain)
        if (local && local.expiresAt > Date.now()) {
            cdpEmailMxValidationTotal.inc({ result: local.transient ? 'transient_backoff' : 'hit_local' })
            return local.deliverable
        }

        const existing = this.inFlight.get(domain)
        if (existing) {
            return existing
        }
        const promise = this.resolveUncached(domain).finally(() => this.inFlight.delete(domain))
        this.inFlight.set(domain, promise)
        return promise
    }

    private async resolveUncached(domain: string): Promise<boolean> {
        const cached = await this.readValkey(domain)
        if (cached !== null) {
            cdpEmailMxValidationTotal.inc({ result: 'hit_valkey' })
            this.setLocal(domain, {
                deliverable: cached,
                expiresAt: Date.now() + (cached ? POSITIVE_TTL_MS : NEGATIVE_TTL_MS),
            })
            return cached
        }

        const status = await this.dnsLookup(domain)
        if (status === 'transient') {
            cdpEmailMxValidationTotal.inc({ result: 'transient_error' })
            this.setLocal(domain, { deliverable: true, transient: true, expiresAt: Date.now() + TRANSIENT_BACKOFF_MS })
            return true
        }

        const deliverable = status === 'valid'
        cdpEmailMxValidationTotal.inc({ result: deliverable ? 'valid' : 'invalid_domain' })
        this.setLocal(domain, {
            deliverable,
            expiresAt: Date.now() + (deliverable ? POSITIVE_TTL_MS : NEGATIVE_TTL_MS),
        })
        await this.writeValkey(domain, deliverable)
        return deliverable
    }

    private async dnsLookup(domain: string): Promise<'valid' | 'invalid' | 'transient'> {
        let mxRecords: MxRecord[]
        try {
            mxRecords = await this.resolver.resolveMx(domain)
        } catch (error) {
            const outcome = classifyDnsError(error)
            if (outcome === 'transient') {
                return 'transient'
            }
            mxRecords = []
        }

        if (mxRecords.length > 0) {
            const hasRealExchange = mxRecords.some((r) => r.exchange && r.exchange !== '.')
            return hasRealExchange ? 'valid' : 'invalid'
        }

        const a = await this.tryResolve(() => this.resolver.resolve4(domain))
        if (a === 'transient') {
            return 'transient'
        }
        if (a === 'has') {
            return 'valid'
        }
        const aaaa = await this.tryResolve(() => this.resolver.resolve6(domain))
        if (aaaa === 'transient') {
            return 'transient'
        }
        return aaaa === 'has' ? 'valid' : 'invalid'
    }

    private async tryResolve(fn: () => Promise<unknown[]>): Promise<ResolveOutcome> {
        try {
            const records = await fn()
            return records.length > 0 ? 'has' : 'none'
        } catch (error) {
            return classifyDnsError(error)
        }
    }

    private setLocal(domain: string, entry: CacheEntry): void {
        if (!this.localCache.has(domain) && this.localCache.size >= MAX_LOCAL_CACHE_DOMAINS) {
            const oldest = this.localCache.keys().next().value
            if (oldest !== undefined) {
                this.localCache.delete(oldest)
            }
        }
        this.localCache.set(domain, entry)
    }

    private async readValkey(domain: string): Promise<boolean | null> {
        if (!this.valkey) {
            return null
        }
        const value = await this.valkey
            .useClient({ name: 'email-mx-read', failOpen: true }, (client) => client.get(VALKEY_KEY_PREFIX + domain))
            .catch(() => null)
        if (value === '1') {
            return true
        }
        if (value === '0') {
            return false
        }
        return null
    }

    private async writeValkey(domain: string, deliverable: boolean): Promise<void> {
        if (!this.valkey) {
            return
        }
        const ttlSeconds = Math.floor((deliverable ? POSITIVE_TTL_MS : NEGATIVE_TTL_MS) / 1000)
        await this.valkey
            .useClient({ name: 'email-mx-write', failOpen: true }, (client) =>
                client.set(VALKEY_KEY_PREFIX + domain, deliverable ? '1' : '0', 'EX', ttlSeconds)
            )
            .catch(() => undefined)
    }
}
