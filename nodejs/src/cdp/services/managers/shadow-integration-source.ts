import { randomBytes as cryptoRandomBytes } from 'node:crypto'
import { Counter } from 'prom-client'

import { IntegrationReference, legacyIdOfReference } from '~/cdp/utils/integration-reference'
import { parseJSON } from '~/common/utils/json-parse'
import { logger } from '~/common/utils/logger'
import { evaluateFeatureFlags } from '~/common/utils/posthog'

import { CREDENTIALS_SERVICE_MAX_REFS, CredentialsServiceClient } from './credentials-service-client'
import {
    PostgresShadowRow,
    ShadowComparison,
    ShadowReadOutcome,
    compareResolved,
    hasLossyNumber,
    outcomeForErrorKind,
    toShadowReadOutcome,
} from './integration-shadow-compare'
import { IntegrationSource, IntegrationSourceRecord } from './integration-source'

export const SHADOW_READ_FLAG = 'integrations-service-shadow-read'
export const DUAL_WRITE_FLAG = 'integrations-service-dual-write'
/** The caller name for the credentials service client of the shadow, so the audit log keeps shadow reads apart. */
export const SHADOW_CREDENTIALS_CALLER = 'integrations-shadow'

const ALL_KINDS = '*'
const DEFAULT_SAMPLE_PERCENT = 100
const FLAG_CACHE_TTL_MS = 60_000
const MAX_CACHE_ENTRIES = 10_000
const MAX_PENDING_TEAMS = 10
const ROW_INTERVAL_MS = 10 * 60_000
const BUCKET_CAPACITY = 3
const BUCKET_TOKENS_PER_MINUTE = 6
const SALT_BYTES = 32

const shadowReadTotal = new Counter({
    name: 'cdp_integration_shadow_read_total',
    help: 'Integration reads that CDP compared with the credentials service, by kind and outcome.',
    labelNames: ['kind', 'outcome'],
})

export type ShadowTeamIdentity = { id: number; uuid: string; organizationId: string }

export type ShadowFlagValue = { enabled: boolean; payload: unknown }

/**
 * Evaluates the given flags for one team. A flag with no evaluation maps to undefined. The source
 * caches the result per team, so this runs at most once per team per cache TTL.
 */
export type ShadowFlagEvaluator = (
    team: ShadowTeamIdentity,
    flagKeys: readonly string[]
) => Promise<Record<string, ShadowFlagValue | undefined>>

export type ShadowFlagEvaluationInputs = {
    distinctId: string
    groups: Record<string, string>
    personProperties: Record<string, string>
    groupProperties: Record<string, Record<string, string>>
}

/**
 * The same inputs that `posthog/integrations/rollout.py` gives the dual-write flag, plus a `region`
 * person property. Team ids clash across regions, so flag conditions target organization ids.
 */
export function shadowFlagEvaluationInputs(team: ShadowTeamIdentity, region: string): ShadowFlagEvaluationInputs {
    const teamId = String(team.id)
    // As in Django: self-hosted and dev have no CLOUD_DEPLOYMENT, and an empty region must not match a condition.
    const personProperties: Record<string, string> = region ? { team_id: teamId, region } : { team_id: teamId }
    return {
        distinctId: team.uuid,
        groups: { organization: team.organizationId, project: teamId },
        personProperties,
        groupProperties: { organization: { id: team.organizationId }, project: { id: teamId } },
    }
}

/**
 * The production evaluator: one remote evaluation of all `flagKeys` for the team. `region` is the
 * `CLOUD_DEPLOYMENT` of this process.
 */
export function posthogShadowFlagEvaluator(
    region: string,
    client?: Parameters<typeof evaluateFeatureFlags>[3]
): ShadowFlagEvaluator {
    return (team, flagKeys) => {
        const { distinctId, ...options } = shadowFlagEvaluationInputs(team, region)
        return evaluateFeatureFlags(distinctId, flagKeys, options, client)
    }
}

type ParsedPayload = { kinds: ReadonlySet<string>; samplePercent: number }

const NO_KINDS: ParsedPayload = { kinds: new Set(), samplePercent: DEFAULT_SAMPLE_PERCENT }

function parsePayloadObject(payload: unknown): Record<string, unknown> | null {
    if (typeof payload === 'string') {
        try {
            payload = parseJSON(payload)
        } catch {
            return null
        }
    }
    return typeof payload === 'object' && payload !== null && !Array.isArray(payload)
        ? (payload as Record<string, unknown>)
        : null
}

export function parseFlagPayload(payload: unknown): ParsedPayload {
    const object = parsePayloadObject(payload)
    if (object === null) {
        return NO_KINDS
    }
    const kinds = object.kinds
    if (!Array.isArray(kinds) || !kinds.every((kind) => typeof kind === 'string' && kind.length > 0)) {
        return NO_KINDS
    }
    let samplePercent = DEFAULT_SAMPLE_PERCENT
    if (object.sample_percent !== undefined) {
        const value = object.sample_percent
        if (typeof value !== 'number' || !Number.isFinite(value) || value < 1 || value > 100) {
            return NO_KINDS
        }
        samplePercent = value
    }
    return { kinds: new Set(kinds.includes(ALL_KINDS) ? [ALL_KINDS] : kinds), samplePercent }
}

function kindsOf(value: ShadowFlagValue | undefined): ParsedPayload {
    // The payload of a `false` result must not enable a team outside the rollout.
    return value?.enabled ? parseFlagPayload(value.payload) : NO_KINDS
}

function holdsKind(kinds: ReadonlySet<string>, kind: string): boolean {
    return kinds.has(ALL_KINDS) || kinds.has(kind)
}

export type TeamShadowGate = { shadow: ParsedPayload; dualWriteKinds: ReadonlySet<string> }

const GATE_OFF: TeamShadowGate = { shadow: NO_KINDS, dualWriteKinds: new Set() }

class BoundedMap<K, V> {
    private entries = new Map<K, V>()

    constructor(private readonly maxEntries: number) {}

    get(key: K): V | undefined {
        return this.entries.get(key)
    }

    set(key: K, value: V): void {
        this.entries.delete(key)
        while (this.entries.size >= this.maxEntries) {
            this.entries.delete(this.entries.keys().next().value as K)
        }
        this.entries.set(key, value)
    }

    delete(key: K): void {
        this.entries.delete(key)
    }

    get size(): number {
        return this.entries.size
    }
}

export class ShadowRowLimiter {
    private admittedAt: BoundedMap<string, number>

    constructor(
        private readonly now: () => number = Date.now,
        private readonly intervalMs: number = ROW_INTERVAL_MS,
        maxEntries: number = MAX_CACHE_ENTRIES
    ) {
        this.admittedAt = new BoundedMap(maxEntries)
    }

    public isEligible(key: string): boolean {
        const last = this.admittedAt.get(key)
        return last === undefined || this.now() - last >= this.intervalMs
    }

    public record(key: string): void {
        this.admittedAt.set(key, this.now())
    }

    public admit(key: string): boolean {
        if (!this.isEligible(key)) {
            return false
        }
        this.record(key)
        return true
    }

    public get size(): number {
        return this.admittedAt.size
    }
}

export class ShadowTokenBucket {
    private tokens: number
    private updatedAt: number

    constructor(
        private readonly now: () => number = Date.now,
        private readonly capacity: number = BUCKET_CAPACITY,
        private readonly tokensPerMinute: number = BUCKET_TOKENS_PER_MINUTE
    ) {
        this.tokens = capacity
        this.updatedAt = now()
    }

    public take(): boolean {
        const now = this.now()
        const elapsed = Math.max(0, now - this.updatedAt)
        this.tokens = Math.min(this.capacity, this.tokens + (elapsed * this.tokensPerMinute) / 60_000)
        this.updatedAt = now
        if (this.tokens < 1) {
            return false
        }
        this.tokens -= 1
        return true
    }
}

export type ShadowIntegrationSourceOptions = {
    primary: IntegrationSource
    client: Pick<CredentialsServiceClient, 'isConfigured' | 'resolve'>
    getTeam: (teamId: number) => Promise<ShadowTeamIdentity | null>
    evaluateFlags: ShadowFlagEvaluator
    now?: () => number
    random?: () => number
    randomBytes?: (size: number) => Buffer
    strictOutcomes?: boolean
}

/**
 * Returns what the primary (Postgres) source loads, unchanged. Off the load path, it compares a
 * sample of the loaded rows with the credentials service `resolve` route and counts the outcome.
 */
export class ShadowIntegrationSource implements IntegrationSource {
    public readonly name: string

    private readonly primary: IntegrationSource
    private readonly client: ShadowIntegrationSourceOptions['client']
    private readonly getTeam: ShadowIntegrationSourceOptions['getTeam']
    private readonly evaluateFlags: ShadowFlagEvaluator
    private readonly now: () => number
    private readonly random: () => number
    private readonly randomBytes: (size: number) => Buffer
    private readonly strictOutcomes: boolean
    private readonly gates: BoundedMap<number, { expiresAt: number; gate: TeamShadowGate }>
    private readonly gateEvaluations = new Map<number, Promise<TeamShadowGate>>()
    private readonly limiter: ShadowRowLimiter
    private readonly bucket: ShadowTokenBucket
    private readonly pending = new Set<Promise<void>>()

    constructor(options: ShadowIntegrationSourceOptions) {
        this.primary = options.primary
        this.name = options.primary.name
        this.client = options.client
        this.getTeam = options.getTeam
        this.evaluateFlags = options.evaluateFlags
        this.now = options.now ?? Date.now
        this.random = options.random ?? Math.random
        this.randomBytes = options.randomBytes ?? cryptoRandomBytes
        this.strictOutcomes = options.strictOutcomes ?? process.env.NODE_ENV === 'test'
        this.gates = new BoundedMap(MAX_CACHE_ENTRIES)
        this.limiter = new ShadowRowLimiter(this.now)
        this.bucket = new ShadowTokenBucket(this.now)
    }

    public async load(
        references: IntegrationReference[]
    ): Promise<Record<IntegrationReference, IntegrationSourceRecord>> {
        const records = await this.primary.load(references)
        this.startShadow(records)
        return records
    }

    public async loadFromPrimary(
        references: IntegrationReference[]
    ): Promise<Record<IntegrationReference, IntegrationSourceRecord>> {
        return this.primary.loadFromPrimary ? await this.primary.loadFromPrimary(references) : {}
    }

    /** Resolves when the shadow work started so far has ended. The load path never calls it. */
    public async settled(): Promise<void> {
        while (this.pending.size > 0) {
            await Promise.all(this.pending)
        }
    }

    private startShadow(records: Record<IntegrationReference, IntegrationSourceRecord>): void {
        try {
            const available = MAX_PENDING_TEAMS - this.pending.size
            if (available <= 0 || !this.client.isConfigured()) {
                return
            }
            for (const [teamId, batch] of this.groupCandidates(records, available)) {
                const gate = this.cachedGate(teamId)
                if (gate && this.random() * 100 >= gate.shadow.samplePercent) {
                    continue
                }
                const rows = batch.map(snapshotRow)
                const work = this.shadowTeam(teamId, rows, gate)
                    .catch((error) => this.logFailure(teamId, error))
                    .finally(() => this.pending.delete(work))
                this.pending.add(work)
            }
        } catch (error) {
            this.logFailure(null, error)
        }
    }

    private groupCandidates(
        records: Record<IntegrationReference, IntegrationSourceRecord>,
        available: number
    ): Map<number, IntegrationSourceRecord[]> {
        const byTeam = new Map<number, IntegrationSourceRecord[]>()
        for (const record of Object.values(records)) {
            const { team_id, kind } = record.integration
            const batch = byTeam.get(team_id)
            if (batch ? batch.length >= CREDENTIALS_SERVICE_MAX_REFS : byTeam.size >= available) {
                continue
            }
            const gate = this.cachedGate(team_id)
            if (gate && !holdsKind(gate.shadow.kinds, kind)) {
                continue
            }
            const key = rowKey(team_id, record.reference)
            const dualWriteOff = gate && !holdsKind(gate.dualWriteKinds, kind)
            if (gate && !this.limiter.isEligible(dualWriteOff ? `dual_write_off:${key}` : key)) {
                continue
            }
            if (batch) {
                batch.push(record)
            } else {
                byTeam.set(team_id, [record])
            }
        }
        return byTeam
    }

    private async shadowTeam(teamId: number, rows: PostgresShadowRow[], cachedGate?: TeamShadowGate): Promise<void> {
        const gate = await (cachedGate ?? this.gateFor(teamId))
        const shadowed = rows.filter((row) => holdsKind(gate.shadow.kinds, row.kind))
        if (shadowed.length === 0 || (!cachedGate && this.random() * 100 >= gate.shadow.samplePercent)) {
            return
        }

        let inFlight: PostgresShadowRow[] = []
        try {
            for (const row of shadowed) {
                const key = rowKey(teamId, row.reference)
                if (!holdsKind(gate.dualWriteKinds, row.kind)) {
                    if (this.limiter.admit(`dual_write_off:${key}`)) {
                        this.count(row.kind, 'dual_write_off')
                    }
                    continue
                }
                if (!this.limiter.isEligible(key)) {
                    continue
                }
                if (hasLossyNumber(row.config) || hasLossyNumber(row.secrets)) {
                    this.limiter.record(key)
                    this.count(row.kind, 'excluded_lossy_number')
                } else {
                    inFlight.push(row)
                }
            }
            if (inFlight.length === 0 || !this.bucket.take()) {
                return
            }
            for (const row of inFlight) {
                this.limiter.record(rowKey(teamId, row.reference))
            }

            const result = await this.client.resolve(
                teamId,
                inFlight.map((row) => row.reference)
            )
            if (!result.ok) {
                const outcome = outcomeForErrorKind(result.error.kind)
                for (const row of inFlight) {
                    this.count(row.kind, outcome)
                }
                return
            }

            const comparisons = compareResolved(inFlight, result, this.randomBytes(SALT_BYTES))
            inFlight = []
            for (const comparison of comparisons) {
                this.record(teamId, gate, comparison)
            }
        } catch (error) {
            for (const row of inFlight) {
                this.count(row.kind, 'error')
            }
            this.logFailure(teamId, error)
        }
    }

    private record(teamId: number, gate: TeamShadowGate, comparison: ShadowComparison): void {
        // A row the service returned but Postgres did not load carries the service kind, so it
        // counts only when the flags hold that kind.
        if (
            typeof comparison.kind !== 'string' ||
            !holdsKind(gate.shadow.kinds, comparison.kind) ||
            !holdsKind(gate.dualWriteKinds, comparison.kind)
        ) {
            return
        }
        this.count(comparison.kind, comparison.outcome)
        if (comparison.outcome === 'mismatch' || comparison.outcome === 'hidden_keys') {
            logger.warn('[ShadowIntegrationSource]', 'Shadow read differs from the credentials service', {
                teamId,
                legacyId: comparison.legacyId,
                kind: comparison.kind,
                outcome: comparison.outcome,
                differingFields: comparison.differingFields,
            })
        }
    }

    private cachedGate(teamId: number): TeamShadowGate | undefined {
        const cached = this.gates.get(teamId)
        return cached && cached.expiresAt > this.now() ? cached.gate : undefined
    }

    private gateFor(teamId: number): Promise<TeamShadowGate> {
        const inFlight = this.gateEvaluations.get(teamId)
        if (inFlight) {
            return inFlight
        }
        const expiresAt = this.now() + FLAG_CACHE_TTL_MS
        const evaluation = this.evaluateGate(teamId)
            .then((gate) => {
                this.gates.set(teamId, { expiresAt, gate })
                return gate
            })
            .finally(() => this.gateEvaluations.delete(teamId))
        this.gateEvaluations.set(teamId, evaluation)
        return evaluation
    }

    /** Never rejects. A failed evaluation is off and stays cached, so a flag outage does not retry on every load. */
    private async evaluateGate(teamId: number): Promise<TeamShadowGate> {
        try {
            const team = await this.getTeam(teamId)
            if (!team) {
                return GATE_OFF
            }
            const flags = await this.evaluateFlags(team, [SHADOW_READ_FLAG, DUAL_WRITE_FLAG])
            return { shadow: kindsOf(flags[SHADOW_READ_FLAG]), dualWriteKinds: kindsOf(flags[DUAL_WRITE_FLAG]).kinds }
        } catch (error) {
            logger.warn('[ShadowIntegrationSource]', 'Shadow read flag evaluation failed', {
                teamId,
                errorType: errorType(error),
            })
            return GATE_OFF
        }
    }

    private count(kind: string, outcome: ShadowReadOutcome): void {
        shadowReadTotal.labels({ kind, outcome: toShadowReadOutcome(outcome, this.strictOutcomes) }).inc()
    }

    private logFailure(teamId: number | null, error: unknown): void {
        // Only the error type: a message can quote a value of the record.
        logger.warn('[ShadowIntegrationSource]', 'Shadow read failed', { teamId, errorType: errorType(error) })
    }
}

function errorType(error: unknown): string {
    return error instanceof Error ? error.name : typeof error
}

function rowKey(teamId: number, reference: IntegrationReference): string {
    return `${teamId}:${reference}`
}

function snapshotRow(record: IntegrationSourceRecord): PostgresShadowRow {
    const { team_id, kind, config, sensitive_config } = record.integration
    // The caller can modify the primary result while the shadow waits for a flag or a response.
    return {
        reference: record.reference,
        legacyId: legacyIdOfReference(record.reference),
        teamId: team_id,
        kind,
        config: structuredClone(config ?? {}),
        secrets: structuredClone(sensitive_config ?? {}),
        unreadable: record.decryptFailures.length > 0,
        rowVersion: record.rowVersion,
    }
}

export const __testing = { shadowReadTotal }
