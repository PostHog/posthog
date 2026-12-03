import { Code, ConnectError } from '@connectrpc/connect'
import { DateTime } from 'luxon'
import { Counter } from 'prom-client'

import { isDistinctIdUnmergeable } from '~/common/persons/person-utils'
import {
    PersonClaimedByLifecycleOpError,
    PersonTombstoneBlockedError,
} from '~/common/persons/repositories/person-repository'
import { timeoutGuard } from '~/common/utils/db/utils'
import { logger } from '~/common/utils/logger'
import { captureException } from '~/common/utils/posthog'
import { promiseRetry } from '~/common/utils/retries'
import { sleep } from '~/common/utils/utils'
import { emitIngestionWarning } from '~/ingestion/common/ingestion-warnings'

import { PersonContext } from './person-context'
import {
    PersonMergeCallFailedError,
    PersonMergeLimitExceededError,
    PersonMergeNotAppliedError,
    PersonMergeRaceConditionError,
    PersonMergeResponseMismatchError,
    PersonMergeResult,
    PersonMergeUnsettledError,
    SourcePersonHasDistinctIdsError,
    SourcePersonNotFoundError,
    TargetPersonNotFoundError,
    mergeError,
    mergeSuccess,
} from './person-merge-types'
import { extractEventOps } from './person-update'
import {
    MergeFoldAbortReason,
    MergePersonsRequest,
    MergePersonsResult,
    MergePersonsSourceResult,
} from './persons-store'
import type { PersonsStoreForBatch } from './persons-store-for-batch'

export const mergeFinalFailuresCounter = new Counter({
    name: 'person_merge_final_failure_total',
    help: 'Number of person merge final failures.',
    // The error class is the constructor name rather than the message, so a
    // failure carrying team ids or distinct ids cannot inflate cardinality.
    labelNames: ['backend', 'call', 'error'],
})

export const mergeFoldFallbackCounter = new Counter({
    name: 'person_merge_fold_fallback_total',
    help: 'Number of merge folds abandoned in favor of the sequential path.',
    labelNames: ['reason'],
})

export const mergeResponseMismatchCounter = new Counter({
    name: 'person_merge_response_mismatch_total',
    help: 'Merge responses carrying no verdict for the source that was asked about, which stalls the partition.',
    labelNames: ['call'],
})

export const mergeUnsettledCounter = new Counter({
    name: 'person_merge_unsettled_total',
    help: 'Merges still unsettled after every in-process retry, dropped with the race warning.',
})

export const mergeSettledFailureCounter = new Counter({
    name: 'person_merge_settled_failure_total',
    help: 'Merges the merge backend settled on a verdict that merged nothing.',
})

export const mergeMoveLimitDroppedCounter = new Counter({
    name: 'person_merge_move_limit_dropped_total',
    help: 'Merges lost to the saga move limit, by the path that hit it.',
    labelNames: ['path'],
})

export const mergeClaimDroppedCounter = new Counter({
    name: 'person_merge_claim_dropped_total',
    help: 'Merges dropped because another lifecycle operation held a person through every retry.',
    labelNames: ['call'],
})

export const mergeNotAppliedRetriesCounter = new Counter({
    name: 'person_merge_not_applied_retries_total',
    help: 'Merges the backend refused before running: recovered once accepted, accepted_failed when the accepted call then failed, escalated when the wait gave up and the pipeline retry took over.',
    labelNames: ['call', 'outcome'],
})

export const mergeUnavailableRetriesCounter = new Counter({
    name: 'person_merge_unavailable_retries_total',
    help: 'Merges whose call failed with the leader unavailable through every bounded retry: recovered once a re-send answered, failed when a re-send failed another way, exhausted when the wait gave up and the merge settled as lost.',
    labelNames: ['call', 'outcome'],
})

const RESEND_FIRST_SLEEP_MS = 250
const RESEND_MAX_SLEEP_MS = 2_000

/** One wait budget per batch: merges for one distinct id run serially, so per-event budgets would add up past the stall threshold. */
const batchResendDeadlines = new WeakMap<PersonsStoreForBatch, number>()

type ResendOutcome<E extends Error> =
    | { kind: 'recovered'; result: PersonMergeResult }
    | { kind: 'failed'; error: unknown }
    | { kind: 'exhausted'; last: E; waited: boolean }

function isLeaderUnavailable(error: unknown): error is PersonMergeCallFailedError {
    return (
        error instanceof PersonMergeCallFailedError &&
        error.failure instanceof ConnectError &&
        error.failure.code === Code.Unavailable
    )
}

/** Maps a thrown fold failure to the fallback counter's reason label. */
function foldAbandonReason(error: unknown): MergeFoldAbortReason {
    if (error instanceof PersonClaimedByLifecycleOpError || error instanceof PersonTombstoneBlockedError) {
        return 'conflict'
    }
    if ((error as { code?: string })?.code === '40P01') {
        return 'deadlock'
    }
    return 'error'
}

/**
 * Service responsible for handling person merging operations (identify,
 * alias, merge). Backend-agnostic: it validates the request, hands the
 * whole merge to the store's own machinery via mergePersons, and maps
 * the per-source outcomes onto one result and warning vocabulary.
 */
export class PersonMergeService {
    constructor(private context: PersonContext) {}

    /**
     * Settled verdicts the identity service decides alone are its warnings
     * to publish; emitting them here too would show each refusal twice.
     * Unsettled conflicts, call failures, raw refusals and unknown verdicts
     * stay here, because only this side knows its retries and policy.
     */
    private identityOwnsVerdictWarnings(): boolean {
        return this.context.personStore.backend === 'personhog' && this.context.identityEmitsMergeWarnings
    }

    async handleIdentifyOrAlias(): Promise<PersonMergeResult> {
        /**
         * strategy:
         *   - if the two distinct ids passed don't match and aren't illegal, then mark `is_identified` to be true for the `distinct_id` person
         *   - if a person doesn't exist for either distinct id passed we create the person with both ids
         *   - if only one person exists we add the other distinct id
         *   - if the distinct ids belong to different already existing persons we try to merge them:
         *     - the merge is blocked if the other distinct id (`anon_distinct_id` or `alias` event property) person has `is_identified` true.
         *     - we merge into `distinct_id` person:
         *       - both distinct ids used in the future will map to the person id that was associated with `distinct_id` before
         *       - if person property was defined for both we'll use `distinct_id` person's property going forward
         */
        const timeout = timeoutGuard('Still running "handleIdentifyOrAlias". Timeout warning after 30 sec!')
        try {
            if (
                ['$create_alias', '$merge_dangerously'].includes(this.context.event.event) &&
                this.context.eventProperties['alias']
            ) {
                return await this.merge(
                    String(this.context.eventProperties['alias']),
                    this.context.distinctId,
                    this.context.team.id,
                    this.context.timestamp
                )
            } else if (
                this.context.event.event === '$identify' &&
                '$anon_distinct_id' in this.context.eventProperties
            ) {
                const anonDistinctId = String(this.context.eventProperties['$anon_distinct_id'])
                // Only await the fold path when a plan exists: an extra microtask
                // here measurably shifts event interleaving for plain merges.
                const foldResult = this.context.mergeFoldPlan ? await this.tryFoldedMerge(anonDistinctId) : null
                if (foldResult !== null) {
                    return foldResult
                }
                return await this.merge(
                    anonDistinctId,
                    this.context.distinctId,
                    this.context.team.id,
                    this.context.timestamp
                )
            }
        } catch (e) {
            if (e instanceof PersonClaimedByLifecycleOpError) {
                // Expected contention: another lifecycle op held a person
                // through every retry. Drop with a warning; the counter is
                // the drop-rate signal and the warning is debounced.
                mergeClaimDroppedCounter.labels({ call: this.context.event.event }).inc()
                const warningAck = emitIngestionWarning(this.context.outputs, this.context.team.id, {
                    type: 'merge_race_condition',
                    details: {
                        distinctId: this.context.distinctId,
                        eventUuid: this.context.event.uuid,
                        sourcePersonDistinctId: String(
                            this.context.eventProperties['$anon_distinct_id'] ?? this.context.eventProperties['alias']
                        ),
                        targetPersonDistinctId: this.context.distinctId,
                    },
                    pipelineStep: 'person-merge',
                }).then(() => undefined)
                logger.warn('🤔', 'merge dropped: person claimed by a concurrent lifecycle operation', {
                    team_id: this.context.team.id,
                    distinctId: this.context.distinctId,
                })
                return mergeSuccess(undefined, warningAck, true)
            }
            if (e instanceof PersonMergeResponseMismatchError) {
                // A malformed answer is a bug detector; fail the batch.
                throw e
            }
            if (e instanceof PersonMergeNotAppliedError) {
                // Nothing ran, so there is nothing to settle; the pipeline retry re-sends it.
                throw e
            }
            // PersonMergeCallFailedError falls through: bounded retries ran,
            // so it takes the same give-up the Postgres path has always had.
            mergeFinalFailuresCounter
                .labels({
                    backend: this.context.personStore.backend,
                    call: this.context.event.event,
                    error: e instanceof Error ? e.constructor.name : 'unknown',
                })
                .inc()
            if (e instanceof ConnectError) {
                // A raw refusal is a designed verdict no redelivery can
                // change: acked as a settled loss with the customer-visible
                // warning rather than filling error tracking.
                mergeSettledFailureCounter.inc()
                logger.warn('🤔', 'merge refused deterministically; settled as lost', {
                    team_id: this.context.team.id,
                    distinctId: this.context.distinctId,
                    event_name: this.context.event.event,
                    error: String(e),
                })
                const warningAck = emitIngestionWarning(this.context.outputs, this.context.team.id, {
                    type: 'merge_settled_failure',
                    details: {
                        distinctId: this.context.distinctId,
                        eventUuid: this.context.event.uuid,
                        sourcePersonDistinctId: String(
                            this.context.eventProperties['$anon_distinct_id'] ?? this.context.eventProperties['alias']
                        ),
                        targetPersonDistinctId: this.context.distinctId,
                        outcome: 'refused',
                    },
                    pipelineStep: 'person-merge',
                }).then(() => undefined)
                return mergeSuccess(undefined, warningAck, true)
            } else if (e instanceof PersonMergeCallFailedError) {
                // Bounded retries ran; give up as Postgres does, but warned.
                logger.warn('🤔', 'merge call failed through every retry; given up with a warning', {
                    team_id: this.context.team.id,
                    distinctId: this.context.distinctId,
                    event_name: this.context.event.event,
                    error: String(e),
                })
                const warningAck = emitIngestionWarning(this.context.outputs, this.context.team.id, {
                    type: 'merge_settled_failure',
                    details: {
                        distinctId: this.context.distinctId,
                        eventUuid: this.context.event.uuid,
                        sourcePersonDistinctId: String(
                            this.context.eventProperties['$anon_distinct_id'] ?? this.context.eventProperties['alias']
                        ),
                        targetPersonDistinctId: this.context.distinctId,
                        outcome: 'call_failed',
                    },
                    pipelineStep: 'person-merge',
                }).then(() => undefined)
                return mergeSuccess(undefined, warningAck, true)
            } else {
                captureException(e, {
                    tags: { team_id: this.context.team.id, pipeline_step: 'processPersonsStep' },
                    extra: {
                        location: 'handleIdentifyOrAlias',
                        distinctId: this.context.distinctId,
                        anonId: String(this.context.eventProperties['$anon_distinct_id']),
                        alias: String(this.context.eventProperties['alias']),
                    },
                })
                logger.error('handleIdentifyOrAlias failed', {
                    error: e,
                    team_id: this.context.team.id,
                    distinctId: this.context.distinctId,
                    event_name: this.context.event.event,
                    anon_distinct_id: String(this.context.eventProperties['$anon_distinct_id']),
                    alias: String(this.context.eventProperties['alias']),
                })
            }
        } finally {
            clearTimeout(timeout)
        }
        // For non-merge events or when no merge conditions are met, return success with no person
        return mergeSuccess(undefined, Promise.resolve(), true)
    }

    public async merge(
        otherPersonDistinctId: string,
        mergeIntoDistinctId: string,
        teamId: number,
        timestamp: DateTime
    ): Promise<PersonMergeResult> {
        // No reason to alias person against itself. Done by posthog-node when updating user properties
        if (mergeIntoDistinctId === otherPersonDistinctId) {
            // Create a success result with undefined person to indicate no merge was needed
            return mergeSuccess(undefined, Promise.resolve(), true)
        }
        if (isDistinctIdUnmergeable(mergeIntoDistinctId)) {
            const warningAck = this.emitIllegalDistinctIdWarning(
                mergeIntoDistinctId,
                otherPersonDistinctId,
                this.context.event.uuid
            )
            return mergeSuccess(undefined, warningAck, true)
        }
        if (isDistinctIdUnmergeable(otherPersonDistinctId)) {
            const warningAck = this.emitIllegalDistinctIdWarning(
                otherPersonDistinctId,
                mergeIntoDistinctId,
                this.context.event.uuid
            )
            return mergeSuccess(undefined, warningAck, true)
        }

        this.context.updateIsIdentified = true
        const request = this.buildRequest(
            mergeIntoDistinctId,
            [{ distinctId: otherPersonDistinctId, eventUuid: this.context.event.uuid }],
            timestamp
        )
        // The store owns the whole merge; retryable Postgres conflicts
        // surface as throws and each re-entry runs against fresh state. A
        // raw ConnectError is a deterministic refusal the store
        // deliberately unwrapped; retrying re-runs the same comparison.
        // Mapping inside the retry lets an unsettled verdict re-present the
        // same op id, which the saga's conflict discard was built for.
        const attempt = async (): Promise<PersonMergeResult> =>
            this.mapSingleSourceResult(
                await this.context.personStore.mergePersons(request),
                otherPersonDistinctId,
                mergeIntoDistinctId
            )
        try {
            return await this.mergeWithRetries(attempt)
        } catch (error) {
            if (!(error instanceof PersonMergeUnsettledError || error instanceof PersonMergeRaceConditionError)) {
                throw error
            }
            // Retries exhausted without a settled answer, or a creation race that
            // outlasted them: dropped with the race warning, as Postgres drops a
            // persistent conflict. The drop also counts on the claim-drop series,
            // so the drop rate reads whole across both backends.
            if (error instanceof PersonMergeUnsettledError) {
                mergeUnsettledCounter.inc()
            }
            mergeClaimDroppedCounter.labels({ call: this.context.event.event }).inc()
            const warningAck = emitIngestionWarning(this.context.outputs, teamId, {
                type: 'merge_race_condition',
                details: {
                    sourcePersonDistinctId: otherPersonDistinctId,
                    targetPersonDistinctId: mergeIntoDistinctId,
                    distinctId: mergeIntoDistinctId,
                    eventUuid: this.context.event.uuid,
                },
                pipelineStep: 'person-merge',
                alwaysSend: true,
            }).then(() => undefined)
            logger.warn('🤔', 'merge unresolved through every retry; dropped with the race warning', {
                team_id: teamId,
                distinct_id: mergeIntoDistinctId,
                error: error.constructor.name,
            })
            return mergeSuccess(undefined, warningAck, true)
        }
    }

    private async mergeWithRetries(attempt: () => Promise<PersonMergeResult>): Promise<PersonMergeResult> {
        const bounded = (nonRetriable: (new (...args: any[]) => Error)[]): Promise<PersonMergeResult> =>
            promiseRetry(attempt, 'merge_distinct_ids', undefined, undefined, undefined, nonRetriable)
        const resend = (): Promise<PersonMergeResult> =>
            bounded([ConnectError, PersonMergeResponseMismatchError, PersonMergeNotAppliedError])
        // A call that fails with no verdict ends the run at once. Otherwise each re-send would retry a
        // leader that is still unavailable through the whole bounded run, and the backoff of the wait
        // would not pace the calls.
        const pacedResend = (): Promise<PersonMergeResult> =>
            bounded([
                ConnectError,
                PersonMergeResponseMismatchError,
                PersonMergeNotAppliedError,
                PersonMergeCallFailedError,
            ])
        try {
            return await bounded([ConnectError, PersonMergeResponseMismatchError])
        } catch (error) {
            if (error instanceof PersonMergeNotAppliedError) {
                // Each re-send is a full bounded run, so a verdict the accepted
                // call answers keeps the retries it would have had without the wait.
                return await this.waitOutNotApplied(resend, pacedResend, error)
            }
            if (isLeaderUnavailable(error)) {
                return await this.waitOutLeaderUnavailable(pacedResend, error)
            }
            throw error
        }
    }

    /** The wait is for capacity, not for a saga, so it cannot stack on a saga deadline. */
    private async waitOutNotApplied(
        attempt: () => Promise<PersonMergeResult>,
        unavailableAttempt: () => Promise<PersonMergeResult>,
        refusal: PersonMergeNotAppliedError
    ): Promise<PersonMergeResult> {
        const call = this.context.event.event
        const outcome = await this.resendUntilBatchDeadline(
            attempt,
            refusal,
            (error): error is PersonMergeNotAppliedError => error instanceof PersonMergeNotAppliedError
        )
        if (outcome.kind === 'recovered') {
            mergeNotAppliedRetriesCounter.labels({ call, outcome: 'recovered' }).inc()
            return outcome.result
        }
        if (outcome.kind === 'failed') {
            if (isLeaderUnavailable(outcome.error)) {
                // The refusal cleared and the leader then went away. Both waits share the batch
                // deadline, so this continues the same wait and adds no time to it.
                return await this.waitOutLeaderUnavailable(unavailableAttempt, outcome.error, true)
            }
            mergeNotAppliedRetriesCounter.labels({ call, outcome: 'accepted_failed' }).inc()
            throw outcome.error
        }
        // A spent budget is re-entered by every pipeline step retry of the same
        // event, so counting those would report one escalation as five.
        if (outcome.waited) {
            mergeNotAppliedRetriesCounter.labels({ call, outcome: 'escalated' }).inc()
            logger.warn('🤔', 'merge refused before it ran through every re-send; escalated to the pipeline retry', {
                team_id: this.context.team.id,
                distinctId: this.context.distinctId,
                event_name: call,
                reason: outcome.last.reason,
            })
        }
        throw Object.assign(outcome.last, { isRetriable: true as const })
    }

    private async waitOutLeaderUnavailable(
        attempt: () => Promise<PersonMergeResult>,
        failure: PersonMergeCallFailedError,
        // A merge handed over from the refused wait has waited, even when no budget is left to wait here.
        alreadyWaited = false
    ): Promise<PersonMergeResult> {
        const call = this.context.event.event
        const outcome = await this.resendUntilBatchDeadline(attempt, failure, isLeaderUnavailable)
        if (outcome.kind === 'recovered') {
            mergeUnavailableRetriesCounter.labels({ call, outcome: 'recovered' }).inc()
            return outcome.result
        }
        if (outcome.kind === 'failed') {
            mergeUnavailableRetriesCounter.labels({ call, outcome: 'failed' }).inc()
            throw outcome.error
        }
        if (outcome.waited || alreadyWaited) {
            mergeUnavailableRetriesCounter.labels({ call, outcome: 'exhausted' }).inc()
        }
        throw outcome.last
    }

    private async resendUntilBatchDeadline<E extends Error>(
        attempt: () => Promise<PersonMergeResult>,
        first: E,
        keepsWaiting: (error: unknown) => error is E
    ): Promise<ResendOutcome<E>> {
        const deadline = this.batchResendDeadline()
        let sleepMs = RESEND_FIRST_SLEEP_MS
        let last = first
        let waited = false
        for (let remaining = deadline - Date.now(); remaining > 0; remaining = deadline - Date.now()) {
            waited = true
            // Jittered so a fleet waiting out one burst does not re-herd the backend.
            await sleep(Math.min(remaining, sleepMs * (0.5 + Math.random() * 0.5)))
            sleepMs = Math.min(sleepMs * 2, RESEND_MAX_SLEEP_MS)
            try {
                return { kind: 'recovered', result: await attempt() }
            } catch (error) {
                if (!keepsWaiting(error)) {
                    return { kind: 'failed', error }
                }
                last = error
            }
        }
        return { kind: 'exhausted', last, waited }
    }

    private batchResendDeadline(): number {
        const store = this.context.personStore
        let deadline = batchResendDeadlines.get(store)
        if (deadline === undefined) {
            deadline = Date.now() + this.context.mergeResendWaitMs
            batchResendDeadlines.set(store, deadline)
        }
        return deadline
    }

    /**
     * One request for either backend, single-source or folded. The event
     * uuid doubles as the op id: retries re-enter with the same id and
     * must not merge twice.
     */
    private buildRequest(
        targetDistinctId: string,
        sources: { distinctId: string; eventUuid: string }[],
        timestamp: DateTime,
        triggerSourceDistinctId?: string
    ): MergePersonsRequest {
        return {
            teamId: this.context.team.id,
            targetDistinctId,
            sources,
            triggerSourceDistinctId,
            eventOps: extractEventOps(this.context.event, this.context.updateAllProperties),
            eventUuid: this.context.event.uuid,
            allowIdentifiedSources: this.context.event.event === '$merge_dangerously',
            mergeMode: this.context.mergeMode,
            // Passed as the event stated it, pre-epoch values included:
            // clamping here would rewrite the created_at Postgres records
            // for a merge-born person.
            createdAtMs: timestamp.toMillis(),
        }
    }

    /**
     * Folded-merge entry for $identify events that are part of a MergeFoldPlan.
     * Returns null when the event should fall through to the sequential merge
     * path (no plan, pair not planned, plan abandoned, or fold not applicable).
     */
    private async tryFoldedMerge(anonDistinctId: string): Promise<PersonMergeResult | null> {
        const plan = this.context.mergeFoldPlan
        if (
            !plan ||
            plan.targetDistinctId !== this.context.distinctId ||
            !plan.pairs.some((pair) => pair.anonDistinctId === anonDistinctId)
        ) {
            return null
        }

        if (plan.status === 'abandoned') {
            return null
        }

        if (plan.status === 'executed') {
            this.context.updateIsIdentified = true
            return mergeSuccess(plan.mergedPerson, Promise.resolve(), true)
        }

        if (isDistinctIdUnmergeable(plan.targetDistinctId)) {
            // The sequential path emits the per-event warning.
            plan.status = 'abandoned'
            mergeFoldFallbackCounter.labels({ reason: 'illegal_target' }).inc()
            return null
        }

        this.context.updateIsIdentified = true
        const request = this.buildRequest(
            plan.targetDistinctId,
            plan.pairs.map((pair) => ({ distinctId: pair.anonDistinctId, eventUuid: pair.eventUuid })),
            this.context.timestamp,
            anonDistinctId
        )

        let result: MergePersonsResult
        try {
            result = await this.context.personStore.mergePersons(request)
        } catch (error) {
            if (error instanceof PersonMergeResponseMismatchError) {
                // A malformed response is not a fold-shaped failure the
                // sequential path can retry around, so it has to reach the
                // batch instead of being absorbed by the fallback.
                throw error
            }
            // A no-verdict call falls back too: a fence the saga still
            // holds drops sequential merges with race warnings until the
            // sweeper settles it.
            // Any other failure falls back to the sequential path: the current
            // event re-runs its own merge (a no-op if the fold partially
            // landed), and later events process individually with full retries.
            this.abandonFold(plan, foldAbandonReason(error))
            logger.warn('🤔', 'folded merge failed, falling back to sequential merges', {
                team_id: this.context.team.id,
                distinct_id: plan.targetDistinctId,
                pairs: plan.pairs.length,
                error,
            })
            return null
        }
        if (result.foldAborted) {
            // Abandon before the await, so a rejected ack cannot leave the
            // plan re-attempting folds.
            this.abandonFold(plan, result.foldAborted)
            // An abort can still carry an ack (a bootstrap committed before
            // the fold); awaiting keeps the event from acking ahead of its
            // own writes.
            if (result.kafkaAck) {
                await result.kafkaAck
            }
            return null
        }
        // Every requested source must carry a verdict; a response missing
        // one is malformed, not an answer.
        for (const source of request.sources) {
            if (!result.results.some((r) => r.sourceDistinctId === source.distinctId)) {
                mergeResponseMismatchCounter.labels({ call: this.context.event.event }).inc()
                logger.error('fold response carried no verdict for a requested source; failing the batch', {
                    team_id: this.context.team.id,
                    event_uuid: this.context.event.uuid,
                    source_distinct_id: source.distinctId,
                    target_distinct_id: request.targetDistinctId,
                })
                throw new PersonMergeResponseMismatchError(
                    `merge response for team ${this.context.team.id} carried no verdict for a folded source`
                )
            }
        }
        if (!result.survivor) {
            const reason = result.results[0]?.outcome === 'skipped_move_limit' ? 'limit' : 'error'
            this.abandonFold(plan, reason)
            logger.warn('🤔', 'folded merge settled without a survivor, falling back to sequential merges', {
                team_id: this.context.team.id,
                distinct_id: plan.targetDistinctId,
                pairs: plan.pairs.length,
                reason,
            })
            return null
        }

        // A verdict this build cannot name comes from a backend a release
        // ahead, so whether that source merged is unknown. The fold gives up
        // rather than ack the whole run on that unknown, and each event
        // decides for itself.
        const unnamed = result.results.find((source) => source.outcome === 'unknown')
        if (unnamed !== undefined) {
            this.abandonFold(plan, 'error')
            logger.warn('🤔', 'fold settled a source on a verdict this build cannot name', {
                team_id: this.context.team.id,
                source_distinct_id: unnamed.sourceDistinctId,
                target_distinct_id: request.targetDistinctId,
                pairs: plan.pairs.length,
            })
            return null
        }

        plan.status = 'executed'
        plan.mergedPerson = result.survivor
        // Warning acks ride the result's kafkaAck to the batch-end await
        // rather than blocking here. Warnings are diagnostics; a committed
        // fold must still return its result and ack when they fail.
        const warningsAck = this.emitFoldWarnings(result.results, request).catch((error) => {
            logger.warn('🤔', 'fold warning emission failed', { team_id: this.context.team.id, error })
        })
        return mergeSuccess(
            result.survivor,
            Promise.all([result.kafkaAck ?? Promise.resolve(), warningsAck]).then(() => undefined),
            true
        )
    }

    private abandonFold(plan: NonNullable<PersonContext['mergeFoldPlan']>, reason: MergeFoldAbortReason): void {
        plan.status = 'abandoned'
        mergeFoldFallbackCounter.labels({ reason }).inc()
    }

    /**
     * Maps a single-source merge's outcome onto the caller's result and
     * warning vocabulary, so callers see one merge behavior from both
     * backends.
     */
    private mapSingleSourceResult(
        result: MergePersonsResult,
        otherPersonDistinctId: string,
        mergeIntoDistinctId: string
    ): PersonMergeResult {
        // The verdict is looked up by source rather than taken positionally,
        // so a multi-source response can never be read as this source's
        // answer.
        const sourceResult = result.results.find((source) => source.sourceDistinctId === otherPersonDistinctId)
        if (sourceResult === undefined) {
            // A missing verdict says nothing about what happened, so it
            // must not ack as a settled loss; the saga replays per op id,
            // so failing here stalls the partition by design.
            mergeResponseMismatchCounter.labels({ call: this.context.event.event }).inc()
            logger.error('merge response carried no verdict for its requested source; failing the batch', {
                team_id: this.context.team.id,
                event_uuid: this.context.event.uuid,
                source_distinct_id: otherPersonDistinctId,
                target_distinct_id: mergeIntoDistinctId,
                verdicts: result.results.map((source) => source.sourceDistinctId),
            })
            throw new PersonMergeResponseMismatchError(
                `merge response for team ${this.context.team.id} carried no verdict for its requested source`
            )
        }
        if (sourceResult.settled === false) {
            // The backend states a retry under the same op id can change
            // this answer (claim contention whose record is discarded); the
            // caller retries in place and counts one drop on exhaustion.
            throw new PersonMergeUnsettledError(
                `merge verdict for team ${this.context.team.id} is unsettled; a retry under the same op id may settle it`
            )
        }
        const outcome = sourceResult.outcome
        const survivor = result.survivor ?? undefined
        const kafkaAck = result.kafkaAck ?? Promise.resolve()
        switch (outcome) {
            case 'merged':
            case 'attached':
            case 'noop_same_person':
                return mergeSuccess(survivor, kafkaAck, result.survivorNeedsUpdate ?? true)
            case 'skipped_already_identified': {
                // Warning acks ride the result's kafkaAck to the batch-end
                // await rather than blocking the merge here.
                const warningAck = this.identityOwnsVerdictWarnings()
                    ? Promise.resolve()
                    : emitIngestionWarning(this.context.outputs, this.context.team.id, {
                          type: 'cannot_merge_already_identified',
                          details: {
                              sourcePersonDistinctId: otherPersonDistinctId,
                              targetPersonDistinctId: mergeIntoDistinctId,
                              distinctId: mergeIntoDistinctId,
                              eventUuid: this.context.event.uuid,
                              personId: survivor?.uuid,
                              otherPersonId: sourceResult?.sourcePersonUuid,
                          },
                          pipelineStep: 'person-merge',
                          alwaysSend: true,
                      })
                logger.warn(
                    '🤔',
                    'refused to merge an already identified user via an $identify or $create_alias call',
                    { team_id: this.context.team.id }
                )
                return mergeSuccess(
                    survivor,
                    Promise.all([kafkaAck, warningAck]).then(() => undefined),
                    true
                )
            }
            case 'skipped_illegal': {
                // Both ids are pre-checked in merge(); the saga's own list
                // can be wider, so honor its verdict with the same warning.
                const warningAck = this.identityOwnsVerdictWarnings()
                    ? Promise.resolve()
                    : this.emitIllegalDistinctIdWarning(
                          otherPersonDistinctId,
                          mergeIntoDistinctId,
                          this.context.event.uuid
                      )
                return mergeSuccess(
                    survivor,
                    Promise.all([kafkaAck, warningAck]).then(() => undefined),
                    true
                )
            }
            case 'skipped_conflict':
            case 'skipped_race': {
                // A rival operation kept the persons through every retry;
                // the merge drops with pg's race warning.
                mergeClaimDroppedCounter.labels({ call: this.context.event.event }).inc()
                const warningAck = this.identityOwnsVerdictWarnings()
                    ? Promise.resolve()
                    : emitIngestionWarning(this.context.outputs, this.context.team.id, {
                          type: 'merge_race_condition',
                          details: {
                              sourcePersonDistinctId: otherPersonDistinctId,
                              targetPersonDistinctId: mergeIntoDistinctId,
                              distinctId: mergeIntoDistinctId,
                              eventUuid: this.context.event.uuid,
                              personId: survivor?.uuid,
                              otherPersonId: sourceResult?.sourcePersonUuid,
                          },
                          pipelineStep: 'person-merge',
                          alwaysSend: true,
                      })
                logger.warn('🤔', 'merge race condition detected, too many concurrent merges', {
                    team_id: this.context.team.id,
                })
                return mergeSuccess(
                    survivor,
                    Promise.all([kafkaAck, warningAck]).then(() => undefined),
                    true
                )
            }
            case 'skipped_move_limit':
                // The over-limit path: the caller's merge-mode policy
                // (redirect, DLQ) decides what happens to the event.
                return mergeError(new PersonMergeLimitExceededError('person_merge_move_limit_hit'))
            case 'failed_source_not_found':
                return mergeError(new SourcePersonNotFoundError('Source person no longer exists'))
            case 'failed_target_not_found':
                return mergeError(new TargetPersonNotFoundError('Target person no longer exists'))
            case 'failed_source_has_distinct_ids':
                return mergeError(
                    new SourcePersonHasDistinctIdsError(
                        'Cannot delete source person due to concurrent distinct ID additions'
                    )
                )
            case 'skipped_refused':
            case 'error':
            case 'unknown':
            default: {
                // A settled verdict no retry can change: acked with the
                // warning, never silently; a fresh op id can succeed later.
                // 'unknown' may in fact have merged, so it skips the loss
                // counter.
                if (outcome !== 'unknown') {
                    mergeSettledFailureCounter.inc()
                }
                const warningAck =
                    outcome !== 'unknown' && this.identityOwnsVerdictWarnings()
                        ? Promise.resolve()
                        : emitIngestionWarning(this.context.outputs, this.context.team.id, {
                              type: 'merge_settled_failure',
                              details: {
                                  sourcePersonDistinctId: otherPersonDistinctId,
                                  targetPersonDistinctId: mergeIntoDistinctId,
                                  distinctId: mergeIntoDistinctId,
                                  eventUuid: this.context.event.uuid,
                                  // Both travel because each backend names the person
                                  // differently.
                                  otherPersonId: sourceResult.sourcePersonUuid,
                                  sourcePersonId: sourceResult.sourcePersonId,
                                  outcome,
                              },
                              pipelineStep: 'person-merge',
                          })
                logger.warn(
                    '🤔',
                    outcome === 'unknown'
                        ? 'merge settled on a verdict this build cannot name; whether it merged is unknown'
                        : 'merge settled without merging; the pair stays unmerged',
                    {
                        team_id: this.context.team.id,
                        outcome,
                        event_uuid: this.context.event.uuid,
                    }
                )
                return mergeSuccess(
                    undefined,
                    Promise.all([kafkaAck, warningAck]).then(() => undefined),
                    true
                )
            }
        }
    }

    /**
     * Per-source warnings for an executed fold, from the same vocabulary
     * the single-source mapper uses. Merge-shaped outcomes warn nothing;
     * conflicts surface as the race-condition warning rather than a
     * throw, because one held source must not fail the whole fold.
     */
    private async emitFoldWarnings(results: MergePersonsSourceResult[], request: MergePersonsRequest): Promise<void> {
        const eventUuidBySource = new Map(request.sources.map((source) => [source.distinctId, source.eventUuid]))
        // Produces are collected and awaited together so a plan full of
        // refused pairs does not serialize warning round-trips.
        const warningAcks: Promise<unknown>[] = []
        const identityOwnsWarnings = this.identityOwnsVerdictWarnings()
        for (const sourceResult of results) {
            const eventUuid = eventUuidBySource.get(sourceResult.sourceDistinctId) ?? this.context.event.uuid
            switch (sourceResult.outcome) {
                case 'skipped_already_identified':
                    if (identityOwnsWarnings) {
                        break
                    }
                    warningAcks.push(
                        emitIngestionWarning(this.context.outputs, this.context.team.id, {
                            type: 'cannot_merge_already_identified',
                            details: {
                                sourcePersonDistinctId: sourceResult.sourceDistinctId,
                                targetPersonDistinctId: request.targetDistinctId,
                                distinctId: request.targetDistinctId,
                                eventUuid,
                                personId: this.context.mergeFoldPlan?.mergedPerson?.uuid,
                                otherPersonId: sourceResult.sourcePersonUuid,
                            },
                            pipelineStep: 'person-merge',
                            alwaysSend: true,
                        })
                    )
                    break
                case 'skipped_illegal':
                    if (identityOwnsWarnings) {
                        break
                    }
                    warningAcks.push(
                        this.emitIllegalDistinctIdWarning(
                            sourceResult.sourceDistinctId,
                            request.targetDistinctId,
                            eventUuid
                        )
                    )
                    break
                case 'skipped_conflict':
                case 'skipped_race':
                    // The same drop the single-source path counts; skipping
                    // it here makes the drop rate read low by the folded share.
                    mergeClaimDroppedCounter.labels({ call: this.context.event.event }).inc()
                    if (identityOwnsWarnings) {
                        break
                    }
                    warningAcks.push(
                        emitIngestionWarning(this.context.outputs, this.context.team.id, {
                            type: 'merge_race_condition',
                            details: {
                                sourcePersonDistinctId: sourceResult.sourceDistinctId,
                                targetPersonDistinctId: request.targetDistinctId,
                                distinctId: request.targetDistinctId,
                                eventUuid,
                                otherPersonId: sourceResult.sourcePersonUuid,
                            },
                            pipelineStep: 'person-merge',
                            alwaysSend: true,
                        })
                    )
                    break
                case 'error':
                    // The op is terminal, so redelivery cannot change the
                    // answer; a fold must record the settled failure or the
                    // loss is invisible.
                    mergeSettledFailureCounter.inc()
                    if (identityOwnsWarnings) {
                        break
                    }
                    warningAcks.push(
                        emitIngestionWarning(this.context.outputs, this.context.team.id, {
                            type: 'merge_settled_failure',
                            details: {
                                distinctId: this.context.distinctId,
                                eventUuid,
                                sourcePersonDistinctId: sourceResult.sourceDistinctId,
                                targetPersonDistinctId: request.targetDistinctId,
                            },
                            pipelineStep: 'person-merge',
                        })
                    )
                    logger.warn('🤔', 'fold settled a source as failed; its merge did not happen', {
                        team_id: this.context.team.id,
                        source_distinct_id: sourceResult.sourceDistinctId,
                        target_distinct_id: request.targetDistinctId,
                        event_uuid: eventUuid,
                    })
                    break
                default:
                    break
            }
        }
        await Promise.all(warningAcks)
    }

    private emitIllegalDistinctIdWarning(
        illegalDistinctId: string,
        otherDistinctId: string,
        eventUuid: string
    ): Promise<void> {
        return emitIngestionWarning(this.context.outputs, this.context.team.id, {
            type: 'cannot_merge_with_illegal_distinct_id',
            details: {
                illegalDistinctId,
                otherDistinctId,
                distinctId: this.context.distinctId,
                eventUuid,
            },
            pipelineStep: 'person-merge',
            alwaysSend: true,
        }).then(() => undefined)
    }

    public getUpdateIsIdentified(): boolean {
        return this.context.updateIsIdentified
    }

    getContext(): PersonContext {
        return this.context
    }
}
