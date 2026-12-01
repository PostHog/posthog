import { v7 as uuidv7 } from 'uuid'

import { buildIntegerMatcher } from '~/common/config/matchers'
import { logger } from '~/common/utils/logger'

import { CyclotronV2Manager } from '../services/cyclotron-v2'
import { CYCLOTRON_QUEUE_ROLES } from '../types'
import {
    RERUN_MAX_WINDOW_DAYS,
    RERUN_QUEUE_NAME,
    RerunFunctionKind,
    RerunJobState,
    RerunRequest,
} from './rerun-job.types'

export interface RerunJobManagerConfig {
    dbUrl: string
    maxConnections?: number
    idleTimeoutMs?: number
    depthLimit?: number
    backgroundDepthCheck?: boolean
    maxCount: number
    runStartPagingTeams?: string
}

export class RerunJobManager {
    private manager: CyclotronV2Manager
    private pagesByRunStart: (teamId: number) => boolean

    constructor(private config: RerunJobManagerConfig) {
        this.pagesByRunStart = buildIntegerMatcher(config.runStartPagingTeams, true)
        this.manager = new CyclotronV2Manager({
            pool: {
                dbUrl: config.dbUrl,
                maxConnections: config.maxConnections,
                idleTimeoutMs: config.idleTimeoutMs,
            },
            depthLimit: config.depthLimit,
            backgroundDepthCheck: config.backgroundDepthCheck,
            ...CYCLOTRON_QUEUE_ROLES,
        })
    }

    async connect(): Promise<void> {
        await this.manager.connect()
    }

    async disconnect(): Promise<void> {
        await this.manager.disconnect()
    }

    async enqueue(
        teamId: number,
        functionKind: RerunFunctionKind,
        functionId: string,
        request: RerunRequest
    ): Promise<string> {
        const start = new Date(request.filter.window_start)
        const end = new Date(request.filter.window_end)
        if (isNaN(start.getTime()) || isNaN(end.getTime())) {
            throw new Error('window_start and window_end must be valid ISO 8601 timestamps')
        }
        if (end.getTime() <= start.getTime()) {
            throw new Error('window_end must be after window_start')
        }
        const maxWindowMs = RERUN_MAX_WINDOW_DAYS * 24 * 60 * 60 * 1000
        if (end.getTime() - start.getTime() > maxWindowMs) {
            throw new Error(`rerun window cannot exceed ${RERUN_MAX_WINDOW_DAYS} days (TTL on hog_invocation_results)`)
        }

        const trimmedIds = request.filter.invocation_ids?.slice(0, this.config.maxCount)
        const filter = { ...request.filter, invocation_ids: trimmedIds }

        const state: RerunJobState = {
            function_kind: functionKind,
            function_id: functionId,
            paging: this.pagesByRunStart(teamId) ? 'run_start' : 'last_row',
            request: { filter, replay_code_sends: request.replay_code_sends === true },
            progress: {
                queued: 0,
                skipped: 0,
                cursor: undefined,
                done: false,
            },
        }

        const jobId = uuidv7()
        await this.manager.createJob({
            id: jobId,
            teamId,
            functionId,
            queueName: RERUN_QUEUE_NAME,
            state: Buffer.from(JSON.stringify(state)),
        })

        logger.info('🎬', 'Enqueued rerun job', {
            rerun_job_id: jobId,
            team_id: teamId,
            function_kind: functionKind,
            function_id: functionId,
            mode: trimmedIds ? 'window_ids' : 'window_filter',
            window_start: filter.window_start,
            window_end: filter.window_end,
            requested_ids_count: trimmedIds?.length ?? 0,
        })

        return jobId
    }
}
