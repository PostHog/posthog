import { HogFlow } from '~/cdp/schema/hogflow'
import {
    HogFlowPersonLookup,
    hogFlowPersonLookup,
    loadHogFlowPerson,
    resolvesByRepointedPerson,
} from '~/cdp/services/hogflows/hogflow-person'
import { applyPendingWake } from '~/cdp/services/hogflows/pending-wake'
import { instrumented } from '~/common/tracing/tracing-utils'
import { logger } from '~/common/utils/logger'
import { PluginsServerConfig } from '~/types'

import { JobQueue } from '../services/job-queue/job-queue.interface'
import { FrequencyCapLine } from '../services/messaging/recipient-preferences.service'
import { ORGANIZATION_DEACTIVATED_FAILURE } from '../services/organization-admission'
import {
    CyclotronJobInvocation,
    CyclotronJobInvocationHogFlow,
    CyclotronJobInvocationResult,
    HogFlowInvocationContext,
} from '../types'
import { convertToHogFunctionFilterGlobal } from '../utils/hog-function-filtering'
import { createCanceledInvocationResult, createInvocationResult } from '../utils/invocation-utils'
import { CdpConsumerBaseDeps } from './cdp-base.consumer'
import { CdpCyclotronWorker, TerminalFailure } from './cdp-cyclotron-worker.consumer'

// Read before the run executes, which replaces the current action state in place.
export function frequencyCapHoldLines(
    invocations: CyclotronJobInvocation[]
): Map<string, { teamId: number; line: FrequencyCapLine }> {
    const lines = new Map<string, { teamId: number; line: FrequencyCapLine }>()
    for (const item of invocations) {
        const line = (item.state as HogFlowInvocationContext | undefined)?.currentAction?.frequencyCapHoldLine
        if (line) {
            lines.set(item.id, { teamId: item.teamId, line })
        }
    }
    return lines
}

type LoadHogFlowsResult = {
    loadedInvocations: CyclotronJobInvocationHogFlow[]
    canceledResults: CyclotronJobInvocationResult[]
}

export class CdpCyclotronWorkerHogFlow extends CdpCyclotronWorker {
    protected override name = 'CdpCyclotronWorkerHogFlow'

    constructor(config: PluginsServerConfig, deps: CdpConsumerBaseDeps, jobQueue: JobQueue) {
        super(config, deps, jobQueue, 'hogflow')
    }

    @instrumented('cdpConsumer.handleEachBatch.executeInvocations')
    public override async processInvocations(
        invocations: CyclotronJobInvocation[]
    ): Promise<CyclotronJobInvocationResult[]> {
        const heldLines = frequencyCapHoldLines(invocations)
        const { loadedInvocations, canceledResults } = await this.loadHogFlows(invocations)
        const executed = await Promise.all(loadedInvocations.map((item) => this.hogFlowExecutor.execute(item)))
        const results = [...canceledResults, ...executed]
        await this.releaseLeftFrequencyCapHolds(heldLines, results)
        results.forEach(countPendingTrigger)
        return results
    }

    protected async releaseLeftFrequencyCapHolds(
        heldLines: Map<string, { teamId: number; line: FrequencyCapLine }>,
        results: CyclotronJobInvocationResult[]
    ): Promise<void> {
        const resultsById = new Map(results.map((result) => [result.invocation.id, result]))
        await Promise.all(
            [...heldLines].map(async ([id, { teamId, line }]) => {
                const result = resultsById.get(id)
                const lineNow = (result?.invocation.state as HogFlowInvocationContext | undefined)?.currentAction
                    ?.frequencyCapHoldLine
                // A run dropped while loading has no result and leaves its step too.
                if (!result || result.finished || lineNow?.member !== line.member || lineNow.key !== line.key) {
                    await this.recipientPreferencesService.releaseFrequencyCapHold(teamId, line)
                }
            })
        )
    }

    protected async hogFlowsFor(invocations: CyclotronJobInvocation[]): Promise<Record<HogFlow['id'], HogFlow | null>> {
        return await this.hogFlowManager.getHogFlowsCheckingPrimaryOnMiss(invocations.map((item) => item.functionId))
    }

    @instrumented('cdpConsumer.handleEachBatch.loadHogFlows')
    protected async loadHogFlows(invocations: CyclotronJobInvocation[]): Promise<LoadHogFlowsResult> {
        const failedInvocations: CyclotronJobInvocation[] = []
        const deactivatedInvocations: TerminalFailure[] = []
        const canceledResults: CyclotronJobInvocationResult[] = []
        const hogFlows = await this.hogFlowsFor(invocations.filter((item) => !item.cancelRequestedAt))

        const loadedOrSkipped = await Promise.all(
            invocations.map(async (item): Promise<CyclotronJobInvocationHogFlow | undefined> => {
                // Checked before the team/flow lookups so a cancel-requested run terminates even
                // when its flow or team has since been deleted. The flow lookup here is
                // best-effort and only sets the terminal row's function_kind: a null flow
                // (deleted) or a lookup error still cancels.
                if (item.cancelRequestedAt) {
                    const hogFlow = await this.hogFlowManager.getHogFlow(item.functionId).catch(() => null)
                    canceledResults.push(createCanceledInvocationResult(item, 'Run canceled', hogFlow ?? undefined))
                    return
                }

                // Corrupt JSON, or a sealed state that no key opens, leaves no state to run.
                if (!item.state) {
                    logger.error('⚠️', 'Hog flow invocation has no readable state', { id: item.id })
                    failedInvocations.push(item)
                    return
                }

                // The plaintext fields of an unreadable sealed state are enough to end the run as failed through the
                // result pipeline, which closes its lifecycle row and its email status.
                if (item.stateUnreadable) {
                    logger.error('⚠️', 'Hog flow invocation has no readable state', { id: item.id })
                    const hogFlow = hogFlows[item.functionId] ?? ({ id: item.functionId } as HogFlow)
                    canceledResults.push(
                        createInvocationResult<CyclotronJobInvocationHogFlow>(
                            // Marked sensitive so its snapshot, which lacks the sealed fields, is never re-run.
                            {
                                ...item,
                                state: { ...item.state, sensitive: true },
                                hogFlow,
                            } as CyclotronJobInvocationHogFlow,
                            {},
                            { error: 'The run state could not be decrypted' }
                        )
                    )
                    return
                }

                const team = await this.deps.teamManager.getTeam(item.teamId)
                const hogFlow = hogFlows[item.functionId]
                if (!hogFlow || !team) {
                    logger.error('⚠️', 'Error finding hog flow', {
                        id: item.functionId,
                    })

                    failedInvocations.push(item)
                    this.invocationResultsService.emailStatusService.queueUnavailableRun(item)

                    return
                }

                // A run waking while its workflow is disabled/archived is canceled rather
                // than executed. Runs that wake while the workflow is active proceed
                // normally, so re-enabling before a parked run's wake time releases it.
                if (hogFlow.status !== 'active') {
                    logger.info('⏭️', 'Cancelling hog flow invocation - workflow is no longer active', {
                        id: item.functionId,
                        status: hogFlow.status,
                    })

                    canceledResults.push(
                        createCanceledInvocationResult(item, 'Run canceled: the workflow is no longer active', hogFlow)
                    )

                    return
                }

                const hogFlowInvocationState = item.state as CyclotronJobInvocationHogFlow['state']
                applyPendingWake(hogFlowInvocationState, item.pendingWake)

                if (!this.organizationAdmission.admits(team, 'hog_flow_dispatch')) {
                    deactivatedInvocations.push({
                        invocation: {
                            ...item,
                            state: hogFlowInvocationState,
                            hogFlow,
                        } as CyclotronJobInvocationHogFlow,
                        ...ORGANIZATION_DEACTIVATED_FAILURE,
                    })
                    return
                }

                const personLookup = hogFlowPersonLookup(hogFlow, hogFlowInvocationState)
                // One-shot: consume the flag on this wake-resolution only. Later steps fall back to normal
                // distinct_id-first resolution, which self-heals to the latest survivor if the distinct_id is
                // repointed again (a second merge onto a non-wait step is out of processMoveBatch's scope).
                if (resolvesByRepointedPerson(hogFlowInvocationState)) {
                    delete hogFlowInvocationState.personIdRepointed
                }
                const [person, groups] = await Promise.all([
                    personLookup ? loadHogFlowPerson(this.personsManager, hogFlow, personLookup) : undefined,
                    this.groupsManager.getGroupsForEvent(
                        hogFlow.team_id,
                        hogFlowInvocationState.event.properties,
                        `${this.config.SITE_URL}/project/${hogFlow.team_id}`
                    ),
                ])

                if (!person && hogFlow.trigger?.type === 'event') {
                    logger.warn('⚠️', 'Person not found for hog flow invocation', {
                        hogFlowId: hogFlow.id,
                        distinctId: hogFlowInvocationState.event?.distinct_id || hogFlowInvocationState.personId,
                        invocationId: item.id,
                    })
                }

                // Batch-triggered invocations arrive with an empty event.distinct_id because the
                // blast-radius query returns UUIDs only. The person lookup above resolves one
                // distinct_id for us (when the person has any), so backfill it here so templates
                // defaulting to `{event.distinct_id}` resolve at hog runtime.
                if (!hogFlowInvocationState.event.distinct_id && person?.distinct_id) {
                    hogFlowInvocationState.event.distinct_id = person.distinct_id
                }

                // Persist the resolved person UUID into state so a re-parked wait keeps its person_id
                // even when a later re-resolution transiently misses. clickhouse_person wakes match on
                // person_id only, so a wait parked with person_id = null could never be woken by a
                // person-property change — it would depend entirely on the polling backstop.
                if (person?.id && !hogFlowInvocationState.personId) {
                    hogFlowInvocationState.personId = person.id
                }

                const filterGlobals = convertToHogFunctionFilterGlobal({
                    event: hogFlowInvocationState.event,
                    person,
                    groups,
                    variables: hogFlowInvocationState.variables || {},
                })

                const loaded: CyclotronJobInvocationHogFlow = {
                    ...item,
                    state: hogFlowInvocationState,
                    hogFlow,
                    person,
                    groups,
                    filterGlobals,
                }

                if (personLookup) {
                    const reloadPerson = async (lookup: HogFlowPersonLookup) => {
                        const fresh = await loadHogFlowPerson(this.personsManager, hogFlow, lookup)
                        return {
                            person: fresh,
                            filterGlobals: convertToHogFunctionFilterGlobal({
                                event: hogFlowInvocationState.event,
                                person: fresh,
                                groups,
                                variables: hogFlowInvocationState.variables || {},
                            }),
                        }
                    }
                    loaded.refreshPerson = () => reloadPerson({ ...personLookup, forceFresh: true })
                    // The templates of an api-triggered flow never see person properties.
                    if (this.personsManager.hasConsistentReads && hogFlow.trigger?.type !== 'api') {
                        loaded.loadPersonProperties = (keys) =>
                            reloadPerson({ ...personLookup, forceFresh: false, requiredProperties: keys })
                    }
                }

                return loaded
            })
        )

        await this.cyclotronJobQueue.dequeueInvocations(failedInvocations)
        if (deactivatedInvocations.length) {
            const ended = await this.recordTerminalFailures(deactivatedInvocations)
            ended.forEach(({ invocation }) =>
                this.invocationResultsService.emailStatusService.queueUnavailableRun(
                    invocation,
                    ORGANIZATION_DEACTIVATED_FAILURE.errorKind
                )
            )
            await this.invocationResultsService.emailStatusService.flush()
            await this.cyclotronJobQueue.dequeueInvocations(ended.map(({ invocation }) => invocation))
        }

        const loadedInvocations = loadedOrSkipped.filter((item) => item !== undefined)
        return { loadedInvocations, canceledResults }
    }
}

// The transactional email API and the intake consumer queue runs that skip the trigger pipeline, so the worker counts
// them as triggered when it first runs them.
// The flag is cleared on the state that the job queue persists, so a throttled or rate-limited reschedule of the
// same job does not count it again. A canceled run counts too, because the API accepted it.
export function countPendingTrigger(result: CyclotronJobInvocationResult): void {
    const state = result.invocation.state as CyclotronJobInvocationHogFlow['state'] | null | undefined
    if (!state?.triggerMetricPending) {
        return
    }
    delete state.triggerMetricPending
    result.metrics.push({
        team_id: result.invocation.teamId,
        app_source_id: result.invocation.functionId,
        metric_kind: 'other',
        metric_name: 'triggered',
        count: 1,
        // A send can wait past the hour it was queued, and `conversion_by_start` files the run under that hour.
        timestamp: result.invocation.queueCreatedAt,
    })
}
