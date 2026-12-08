import { HogFlow } from '~/cdp/schema/hogflow'
import {
    cancelInactiveHogFlowResult,
    frequencyCapHoldLines,
    unreadableStateResult,
} from '~/cdp/services/hogflows/hogflow-invocation-runner.service'
import {
    HogFlowPersonLookup,
    hogFlowPersonLookup,
    loadHogFlowPerson,
    resolvesByRepointedPerson,
} from '~/cdp/services/hogflows/hogflow-person'
import { applyPendingWake } from '~/cdp/services/hogflows/pending-wake'
import { instrumented } from '~/common/tracing/tracing-utils'
import { logger } from '~/common/utils/logger'
import { PluginsServerConfig, Team } from '~/types'

import { JobQueue } from '../services/job-queue/job-queue.interface'
import { CyclotronJobInvocation, CyclotronJobInvocationHogFlow, CyclotronJobInvocationResult } from '../types'
import { convertToHogFunctionFilterGlobal } from '../utils/hog-function-filtering'
import { createCanceledInvocationResult } from '../utils/invocation-utils'
import { CdpConsumerBaseDeps } from './cdp-base.consumer'
import { CdpCyclotronWorker } from './cdp-cyclotron-worker.consumer'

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
        await this.hogFlowInvocationRunner.finalizeResults(heldLines, results)
        return results
    }

    protected async hogFlowsFor(invocations: CyclotronJobInvocation[]): Promise<Record<HogFlow['id'], HogFlow | null>> {
        return await this.hogFlowManager.getHogFlowsCheckingPrimaryOnMiss(invocations.map((item) => item.functionId))
    }

    protected countsDispatch(_invocation: CyclotronJobInvocationHogFlow): boolean {
        return true
    }

    @instrumented('cdpConsumer.handleEachBatch.loadHogFlows')
    protected async loadHogFlows(invocations: CyclotronJobInvocation[]): Promise<LoadHogFlowsResult> {
        const failedInvocations: CyclotronJobInvocation[] = []
        const canceledResults: CyclotronJobInvocationResult[] = []
        const dispatchedTeams: Team[] = []
        const deactivatedRuns: CyclotronJobInvocationHogFlow[] = []
        const toRun = invocations.filter((item) => !item.cancelRequestedAt)
        const [hogFlows, deactivatedTeams] = await Promise.all([
            this.hogFlowsFor(toRun),
            this.organizationAdmission.deactivatedTeams(
                toRun.map((item) => item.teamId),
                'hog_flow_dispatch'
            ),
        ])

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
                const unreadableResult = unreadableStateResult(
                    item,
                    hogFlows[item.functionId] ?? ({ id: item.functionId } as HogFlow)
                )
                if (unreadableResult) {
                    canceledResults.push(unreadableResult)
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

                if (this.organizationAdmission.skips(deactivatedTeams.has(item.teamId), 'hog_flow_dispatch')) {
                    deactivatedRuns.push({ ...item, hogFlow } as CyclotronJobInvocationHogFlow)
                    return
                }

                // A run waking while its workflow is disabled/archived is canceled rather
                // than executed. Runs that wake while the workflow is active proceed
                // normally, so re-enabling before a parked run's wake time releases it.
                const inactiveResult = cancelInactiveHogFlowResult(item, hogFlow)
                if (inactiveResult) {
                    canceledResults.push(inactiveResult)
                    return
                }

                const hogFlowInvocationState = item.state as CyclotronJobInvocationHogFlow['state']
                applyPendingWake(hogFlowInvocationState, item.pendingWake)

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
                if (this.countsDispatch(loaded)) {
                    dispatchedTeams.push(team)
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
        await this.endDeactivatedRuns(deactivatedRuns)
        dispatchedTeams.forEach((team) => this.organizationAdmission.countTeam(team, 'hog_flow_dispatch'))

        const loadedInvocations = loadedOrSkipped.filter((item) => item !== undefined)
        return { loadedInvocations, canceledResults }
    }

    private async endDeactivatedRuns(runs: CyclotronJobInvocationHogFlow[]): Promise<void> {
        if (!runs.length) {
            return
        }
        const recorded = await Promise.all(
            runs.map((run) =>
                this.invocationResultsService.invocationResultsRowsService.recordTerminalFailureDurably(run, {
                    errorKind: 'organization_deactivated',
                    error: 'The organization is deactivated, so this run was skipped.',
                })
            )
        )
        const ended = runs.filter((_, i) => recorded[i] || !this.config.HOG_INVOCATION_RESULTS_ENABLED)
        ended.forEach((run) => this.invocationResultsService.emailStatusService.queueUnavailableRun(run))
        await this.invocationResultsService.emailStatusService.flush()
        await this.cyclotronJobQueue.dequeueInvocations(ended)
    }
}
