import { Counter } from 'prom-client'

import { logger } from '~/common/utils/logger'

import { PluginsServerConfig } from '../../types'
import { ConsumerOptions, JobQueue } from '../services/job-queue/job-queue.interface'
import { HogWatcherFunctionState, HogWatcherState, sameWatcherStates } from '../services/monitoring/hog-watcher.service'
import { CrashGuard } from '../services/poison-batch/crash-guard'
import { InvocationQuarantine, recordTerminal } from '../services/poison-batch/quarantine-invocations'
import { QuarantineTracker, createQuarantineTracker } from '../services/poison-batch/quarantine-tracker'
import { CyclotronJobInvocation, CyclotronJobInvocationResult, DEAD_LETTER_QUEUE } from '../types'
import { dualRead } from '../utils/dual-store'
import { CdpCyclotronWorker, CdpCyclotronWorkerDeps } from './cdp-cyclotron-worker.consumer'

const disabledFunctionInvocationsSkipped = new Counter({
    name: 'cdp_dlq_disabled_function_invocations_skipped_total',
    help: 'Invocations the dead letter worker skipped because the watcher disabled their function. recorded wrote a terminal failure row. unrecorded skipped the invocation without a row, because invocation results are off or the invocation names no team or id. failed could not write the row, so the batch fails and is retried.',
    labelNames: ['outcome'],
})

export const SKIPPED_FUNCTION_DISABLED_ERROR_KIND = 'skipped_function_disabled'

const SKIPPED_FUNCTION_DISABLED_FAILURE = {
    errorKind: SKIPPED_FUNCTION_DISABLED_ERROR_KIND,
    error: "This invocation was skipped because the function's status is Disabled.",
}

export class CdpCyclotronDeadLetterWorker extends CdpCyclotronWorker {
    private quarantine: InvocationQuarantine
    private tracker: QuarantineTracker | null

    constructor(config: PluginsServerConfig, deps: CdpCyclotronWorkerDeps, jobQueue: JobQueue) {
        super(config, deps, jobQueue, DEAD_LETTER_QUEUE)
        this.tracker = this.crashGuardSettings ? createQuarantineTracker(config, this.crashGuardSettings.valkey) : null
        this.quarantine = new InvocationQuarantine(
            this.name,
            this.invocationResultsService.invocationResultsRowsService,
            this.tracker
        )
    }

    public override async stop(): Promise<void> {
        this.tracker?.stop()
        await super.stop()
    }

    protected override consumerOptions(): ConsumerOptions {
        const settings = this.crashGuardSettings
        return {
            fetchBatchSize: 1,
            maxBackgroundTasks: 1,
            crashGuard: settings
                ? ({ groupId }) =>
                      new CrashGuard({ ...settings, mode: 'enforce' }, groupId, (messages) =>
                          this.quarantine.setAside(messages)
                      )
                : undefined,
        }
    }

    public override async processInvocations(
        invocations: CyclotronJobInvocation[]
    ): Promise<CyclotronJobInvocationResult[]> {
        return await super.processInvocations(await this.skipDisabledFunctions(invocations))
    }

    private async skipDisabledFunctions(invocations: CyclotronJobInvocation[]): Promise<CyclotronJobInvocation[]> {
        const functionIds = [...new Set(invocations.map((x) => x.functionId).filter(Boolean))]
        if (!functionIds.length) {
            return invocations
        }

        let states: Record<string, HogWatcherFunctionState>
        try {
            states = await dualRead(
                'hog-watcher.getEffectiveStates',
                () => this.hogWatcher.getEffectiveStates(functionIds),
                () => this.hogWatcherMirror.getEffectiveStates(functionIds),
                sameWatcherStates
            )
        } catch (error) {
            logger.warn('⚠️', `${this.name} - could not read the function states, so the batch runs unchecked`, {
                functionIds,
                error: String(error),
            })
            return invocations
        }

        const skipped = invocations.filter((x) => states[x.functionId]?.state === HogWatcherState.disabled)
        if (!skipped.length) {
            return invocations
        }

        const rows = this.invocationResultsService.invocationResultsRowsService
        const outcomes = await Promise.all(
            skipped.map((invocation) => recordTerminal(rows, invocation, SKIPPED_FUNCTION_DISABLED_FAILURE))
        )
        skipped.forEach((invocation, i) => {
            disabledFunctionInvocationsSkipped.labels(outcomes[i]).inc()
            if (outcomes[i] === 'failed') {
                return
            }
            logger.warn('⏭️', `${this.name} - skipped an invocation of a disabled function`, {
                functionId: invocation.functionId,
                teamId: invocation.teamId,
                invocationId: invocation.id,
                errorKind: SKIPPED_FUNCTION_DISABLED_ERROR_KIND,
                recorded: outcomes[i] === 'recorded',
            })
        })
        if (outcomes.includes('failed')) {
            throw new Error('Could not record the terminal failure of an invocation of a disabled function')
        }

        return invocations.filter((x) => !skipped.includes(x))
    }
}
