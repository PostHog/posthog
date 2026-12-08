// AUTO-GENERATED from products/hogs/mcp/tools.yaml + OpenAPI — do not edit
import { z } from 'zod'

import type { Schemas } from '@/api/generated'
import * as orvalSchemas from '@/generated/hogs/api'
import type { Context, ToolBase, ZodObjectAny } from '@/tools/types'

const HogsReportNextStepSchema = () => {
    const HogsTopicsReportNextStepBody = orvalSchemas.HogsTopicsReportNextStepBody()
    const HogsTopicsReportNextStepParams = orvalSchemas.HogsTopicsReportNextStepParams()
    return HogsTopicsReportNextStepParams.omit({ project_id: true }).extend(HogsTopicsReportNextStepBody.shape)
}

const hogsReportNextStep = (): ToolBase<ReturnType<typeof HogsReportNextStepSchema>, Schemas.HogReportStepReceipt> => ({
    name: 'hogs-report-next-step',
    schema: HogsReportNextStepSchema(),
    handler: async (context: Context, params: z.infer<ReturnType<typeof HogsReportNextStepSchema>>) => {
        const projectId = await context.stateManager.getProjectId()
        const body: Record<string, unknown> = {}
        if (params.next_step !== undefined) {
            body['next_step'] = params.next_step
        }
        if (params.text !== undefined) {
            body['text'] = params.text
        }
        if (params.product_change !== undefined) {
            body['product_change'] = params.product_change
        }
        const result = await context.api.request<Schemas.HogReportStepReceipt>({
            method: 'POST',
            path: `/api/projects/${encodeURIComponent(String(projectId))}/hogs/topics/${encodeURIComponent(String(params.id))}/reports/next-step/`,
            body,
        })
        return result
    },
})

const HogsTaskStartSchema = () => {
    const HogsTopicsStartTaskBody = orvalSchemas.HogsTopicsStartTaskBody()
    const HogsTopicsStartTaskParams = orvalSchemas.HogsTopicsStartTaskParams()
    return HogsTopicsStartTaskParams.omit({ project_id: true }).extend(HogsTopicsStartTaskBody.shape)
}

const hogsTaskStart = (): ToolBase<ReturnType<typeof HogsTaskStartSchema>, Schemas.HogsTaskStartOutcome> => ({
    name: 'hogs-task-start',
    schema: HogsTaskStartSchema(),
    handler: async (context: Context, params: z.infer<ReturnType<typeof HogsTaskStartSchema>>) => {
        const projectId = await context.stateManager.getProjectId()
        const body: Record<string, unknown> = {}
        if (params.request_id !== undefined) {
            body['request_id'] = params.request_id
        }
        if (params.title !== undefined) {
            body['title'] = params.title
        }
        if (params.brief !== undefined) {
            body['brief'] = params.brief
        }
        if (params.clone !== undefined) {
            body['clone'] = params.clone
        }
        const result = await context.api.request<Schemas.HogsTaskStartOutcome>({
            method: 'POST',
            path: `/api/projects/${encodeURIComponent(String(projectId))}/hogs/topics/${encodeURIComponent(String(params.id))}/tasks/start/`,
            body,
        })
        return result
    },
})

const HogsTaskWaitSchema = () => {
    const HogsTopicsWaitTasksBody = orvalSchemas.HogsTopicsWaitTasksBody()
    const HogsTopicsWaitTasksParams = orvalSchemas.HogsTopicsWaitTasksParams()
    return HogsTopicsWaitTasksParams.omit({ project_id: true }).extend(HogsTopicsWaitTasksBody.shape)
}

const hogsTaskWait = (): ToolBase<ReturnType<typeof HogsTaskWaitSchema>, Schemas.HogsTaskWaitResult> => ({
    name: 'hogs-task-wait',
    schema: HogsTaskWaitSchema(),
    handler: async (context: Context, params: z.infer<ReturnType<typeof HogsTaskWaitSchema>>) => {
        const projectId = await context.stateManager.getProjectId()
        const body: Record<string, unknown> = {}
        if (params.request_id !== undefined) {
            body['request_id'] = params.request_id
        }
        if (params.item_ids !== undefined) {
            body['item_ids'] = params.item_ids
        }
        const result = await context.api.request<Schemas.HogsTaskWaitResult>({
            method: 'POST',
            path: `/api/projects/${encodeURIComponent(String(projectId))}/hogs/topics/${encodeURIComponent(String(params.id))}/tasks/wait/`,
            body,
        })
        return result
    },
})

const HogsTopicListSchema = () => {
    const HogsTopicsListQueryParams = orvalSchemas.HogsTopicsListQueryParams()
    return HogsTopicsListQueryParams
}

const hogsTopicList = (): ToolBase<ReturnType<typeof HogsTopicListSchema>, Schemas.PaginatedHogsTopicList> => ({
    name: 'hogs-topic-list',
    schema: HogsTopicListSchema(),
    handler: async (context: Context, params: z.infer<ReturnType<typeof HogsTopicListSchema>>) => {
        const projectId = await context.stateManager.getProjectId()
        const result = await context.api.request<Schemas.PaginatedHogsTopicList>({
            method: 'GET',
            path: `/api/projects/${encodeURIComponent(String(projectId))}/hogs/topics/`,
            query: {
                limit: params.limit,
                offset: params.offset,
            },
        })
        return result
    },
})

const HogsTopicGetSchema = () => {
    const HogsTopicsRetrieveParams = orvalSchemas.HogsTopicsRetrieveParams()
    const HogsTopicsRetrieveQueryParams = orvalSchemas.HogsTopicsRetrieveQueryParams()
    return HogsTopicsRetrieveParams.omit({ project_id: true }).extend(HogsTopicsRetrieveQueryParams.shape)
}

const hogsTopicGet = (): ToolBase<ReturnType<typeof HogsTopicGetSchema>, Schemas.HogsTopicDetails> => ({
    name: 'hogs-topic-get',
    schema: HogsTopicGetSchema(),
    handler: async (context: Context, params: z.infer<ReturnType<typeof HogsTopicGetSchema>>) => {
        const projectId = await context.stateManager.getProjectId()
        const result = await context.api.request<Schemas.HogsTopicDetails>({
            method: 'GET',
            path: `/api/projects/${encodeURIComponent(String(projectId))}/hogs/topics/${encodeURIComponent(String(params.id))}/`,
            query: {
                offset: params.offset,
                result_path: params.result_path,
                workflow_server_id: params.workflow_server_id,
            },
        })
        return result
    },
})

const HogsScoutCreateSchema = () => {
    const HogsTopicsCreateScoutBody = orvalSchemas.HogsTopicsCreateScoutBody()
    const HogsTopicsCreateScoutParams = orvalSchemas.HogsTopicsCreateScoutParams()
    return HogsTopicsCreateScoutParams.omit({ project_id: true }).extend(HogsTopicsCreateScoutBody.shape)
}

const hogsScoutCreate = (): ToolBase<ReturnType<typeof HogsScoutCreateSchema>, Schemas.HogsScout> => ({
    name: 'hogs-scout-create',
    schema: HogsScoutCreateSchema(),
    handler: async (context: Context, params: z.infer<ReturnType<typeof HogsScoutCreateSchema>>) => {
        const projectId = await context.stateManager.getProjectId()
        const body: Record<string, unknown> = {}
        if (params.name !== undefined) {
            body['name'] = params.name
        }
        if (params.instructions !== undefined) {
            body['instructions'] = params.instructions
        }
        if (params.connector_server_ids !== undefined) {
            body['connector_server_ids'] = params.connector_server_ids
        }
        if (params.insight_short_id !== undefined) {
            body['insight_short_id'] = params.insight_short_id
        }
        if (params.cron !== undefined) {
            body['cron'] = params.cron
        }
        const result = await context.api.request<Schemas.HogsScout>({
            method: 'POST',
            path: `/api/projects/${encodeURIComponent(String(projectId))}/hogs/topics/${encodeURIComponent(String(params.id))}/scouts/`,
            body,
        })
        return result
    },
})

const HogsScoutSetEnabledSchema = () => {
    const HogsTopicsSetScoutEnabledFromChatBody = orvalSchemas.HogsTopicsSetScoutEnabledFromChatBody()
    const HogsTopicsSetScoutEnabledFromChatParams = orvalSchemas.HogsTopicsSetScoutEnabledFromChatParams()
    return HogsTopicsSetScoutEnabledFromChatParams.omit({ project_id: true }).extend(
        HogsTopicsSetScoutEnabledFromChatBody.shape
    )
}

const hogsScoutSetEnabled = (): ToolBase<ReturnType<typeof HogsScoutSetEnabledSchema>, Schemas.HogsScout> => ({
    name: 'hogs-scout-set-enabled',
    schema: HogsScoutSetEnabledSchema(),
    handler: async (context: Context, params: z.infer<ReturnType<typeof HogsScoutSetEnabledSchema>>) => {
        const projectId = await context.stateManager.getProjectId()
        const body: Record<string, unknown> = {}
        if (params.scout_id !== undefined) {
            body['scout_id'] = params.scout_id
        }
        if (params.enabled !== undefined) {
            body['enabled'] = params.enabled
        }
        const result = await context.api.request<Schemas.HogsScout>({
            method: 'POST',
            path: `/api/projects/${encodeURIComponent(String(projectId))}/hogs/topics/${encodeURIComponent(String(params.id))}/scouts/status/`,
            body,
        })
        return result
    },
})

const HogsRoutineBindSchema = () => {
    const HogsTopicsBindRoutineBody = orvalSchemas.HogsTopicsBindRoutineBody()
    const HogsTopicsBindRoutineParams = orvalSchemas.HogsTopicsBindRoutineParams()
    return HogsTopicsBindRoutineParams.omit({ project_id: true }).extend(HogsTopicsBindRoutineBody.shape)
}

const hogsRoutineBind = (): ToolBase<ReturnType<typeof HogsRoutineBindSchema>, Schemas.HogsRoutine> => ({
    name: 'hogs-routine-bind',
    schema: HogsRoutineBindSchema(),
    handler: async (context: Context, params: z.infer<ReturnType<typeof HogsRoutineBindSchema>>) => {
        const projectId = await context.stateManager.getProjectId()
        const body: Record<string, unknown> = {}
        if (params.workflow_id !== undefined) {
            body['workflow_id'] = params.workflow_id
        }
        if (params.name !== undefined) {
            body['name'] = params.name
        }
        if (params.trigger !== undefined) {
            body['trigger'] = params.trigger
        }
        const result = await context.api.request<Schemas.HogsRoutine>({
            method: 'POST',
            path: `/api/projects/${encodeURIComponent(String(projectId))}/hogs/topics/${encodeURIComponent(String(params.id))}/routines/`,
            body,
        })
        return result
    },
})

const HogsTopicAddContextSchema = () => {
    const HogsTopicsAddContextBody = orvalSchemas.HogsTopicsAddContextBody()
    const HogsTopicsAddContextParams = orvalSchemas.HogsTopicsAddContextParams()
    return HogsTopicsAddContextParams.omit({ project_id: true }).extend(HogsTopicsAddContextBody.shape)
}

const hogsTopicAddContext = (): ToolBase<ReturnType<typeof HogsTopicAddContextSchema>, Schemas.HogsContext> => ({
    name: 'hogs-topic-add-context',
    schema: HogsTopicAddContextSchema(),
    handler: async (context: Context, params: z.infer<ReturnType<typeof HogsTopicAddContextSchema>>) => {
        const projectId = await context.stateManager.getProjectId()
        const body: Record<string, unknown> = {}
        if (params.kind !== undefined) {
            body['kind'] = params.kind
        }
        if (params.origin !== undefined) {
            body['origin'] = params.origin
        }
        if (params.fact_only !== undefined) {
            body['fact_only'] = params.fact_only
        }
        if (params.connector_server_id !== undefined) {
            body['connector_server_id'] = params.connector_server_id
        }
        if (params.connector_for !== undefined) {
            body['connector_for'] = params.connector_for
        }
        if (params.text !== undefined) {
            body['text'] = params.text
        }
        if (params.source_url !== undefined) {
            body['source_url'] = params.source_url
        }
        if (params.source_label !== undefined) {
            body['source_label'] = params.source_label
        }
        if (params.insight_short_id !== undefined) {
            body['insight_short_id'] = params.insight_short_id
        }
        if (params.better_when !== undefined) {
            body['better_when'] = params.better_when
        }
        if (params.role !== undefined) {
            body['role'] = params.role
        }
        if (params.period !== undefined) {
            body['period'] = params.period
        }
        const result = await context.api.request<Schemas.HogsContext>({
            method: 'POST',
            path: `/api/projects/${encodeURIComponent(String(projectId))}/hogs/topics/${encodeURIComponent(String(params.id))}/context/`,
            body,
        })
        return result
    },
})

const HogsTopicEditSchema = () => {
    const HogsTopicsEditInChatBody = orvalSchemas.HogsTopicsEditInChatBody()
    const HogsTopicsEditInChatParams = orvalSchemas.HogsTopicsEditInChatParams()
    return HogsTopicsEditInChatParams.omit({ project_id: true }).extend(HogsTopicsEditInChatBody.shape)
}

const hogsTopicEdit = (): ToolBase<ReturnType<typeof HogsTopicEditSchema>, Schemas.HogCommandReceipt> => ({
    name: 'hogs-topic-edit',
    schema: HogsTopicEditSchema(),
    handler: async (context: Context, params: z.infer<ReturnType<typeof HogsTopicEditSchema>>) => {
        const projectId = await context.stateManager.getProjectId()
        const body: Record<string, unknown> = {}
        if (params.request_id !== undefined) {
            body['request_id'] = params.request_id
        }
        if (params.command !== undefined) {
            body['command'] = params.command
        }
        const result = await context.api.request<Schemas.HogCommandReceipt>({
            method: 'POST',
            path: `/api/projects/${encodeURIComponent(String(projectId))}/hogs/topics/${encodeURIComponent(String(params.id))}/context/edit/`,
            body,
        })
        return result
    },
})

const HogsProposalRespondSchema = () => {
    const HogsTopicsRespondToProposalBody = orvalSchemas.HogsTopicsRespondToProposalBody()
    const HogsTopicsRespondToProposalParams = orvalSchemas.HogsTopicsRespondToProposalParams()
    return HogsTopicsRespondToProposalParams.omit({ project_id: true }).extend(HogsTopicsRespondToProposalBody.shape)
}

const hogsProposalRespond = (): ToolBase<ReturnType<typeof HogsProposalRespondSchema>, Schemas.HogCommandReceipt> => ({
    name: 'hogs-proposal-respond',
    schema: HogsProposalRespondSchema(),
    handler: async (context: Context, params: z.infer<ReturnType<typeof HogsProposalRespondSchema>>) => {
        const projectId = await context.stateManager.getProjectId()
        const body: Record<string, unknown> = {}
        if (params.proposal_id !== undefined) {
            body['proposal_id'] = params.proposal_id
        }
        if (params.approve !== undefined) {
            body['approve'] = params.approve
        }
        const result = await context.api.request<Schemas.HogCommandReceipt>({
            method: 'POST',
            path: `/api/projects/${encodeURIComponent(String(projectId))}/hogs/topics/${encodeURIComponent(String(params.id))}/proposals/respond/`,
            body,
        })
        return result
    },
})

const HogsNeedRespondSchema = () => {
    const HogsTopicsRespondToNeedBody = orvalSchemas.HogsTopicsRespondToNeedBody()
    const HogsTopicsRespondToNeedParams = orvalSchemas.HogsTopicsRespondToNeedParams()
    return HogsTopicsRespondToNeedParams.omit({ project_id: true }).extend(HogsTopicsRespondToNeedBody.shape)
}

const hogsNeedRespond = (): ToolBase<ReturnType<typeof HogsNeedRespondSchema>, Schemas.HogCommandReceipt> => ({
    name: 'hogs-need-respond',
    schema: HogsNeedRespondSchema(),
    handler: async (context: Context, params: z.infer<ReturnType<typeof HogsNeedRespondSchema>>) => {
        const projectId = await context.stateManager.getProjectId()
        const body: Record<string, unknown> = {}
        if (params.need_id !== undefined) {
            body['need_id'] = params.need_id
        }
        if (params.option !== undefined) {
            body['option'] = params.option
        }
        const result = await context.api.request<Schemas.HogCommandReceipt>({
            method: 'POST',
            path: `/api/projects/${encodeURIComponent(String(projectId))}/hogs/topics/${encodeURIComponent(String(params.id))}/needs/respond/`,
            body,
        })
        return result
    },
})

const HogsNeedWithdrawSchema = () => {
    const HogsTopicsWithdrawNeedBody = orvalSchemas.HogsTopicsWithdrawNeedBody()
    const HogsTopicsWithdrawNeedParams = orvalSchemas.HogsTopicsWithdrawNeedParams()
    return HogsTopicsWithdrawNeedParams.omit({ project_id: true }).extend(HogsTopicsWithdrawNeedBody.shape)
}

const hogsNeedWithdraw = (): ToolBase<ReturnType<typeof HogsNeedWithdrawSchema>, Schemas.HogCommandReceipt> => ({
    name: 'hogs-need-withdraw',
    schema: HogsNeedWithdrawSchema(),
    handler: async (context: Context, params: z.infer<ReturnType<typeof HogsNeedWithdrawSchema>>) => {
        const projectId = await context.stateManager.getProjectId()
        const body: Record<string, unknown> = {}
        if (params.need_id !== undefined) {
            body['need_id'] = params.need_id
        }
        if (params.reason !== undefined) {
            body['reason'] = params.reason
        }
        const result = await context.api.request<Schemas.HogCommandReceipt>({
            method: 'POST',
            path: `/api/projects/${encodeURIComponent(String(projectId))}/hogs/topics/${encodeURIComponent(String(params.id))}/needs/withdraw/`,
            body,
        })
        return result
    },
})

const HogsStopWorkSchema = () => {
    const HogsTopicsStopWorkBody = orvalSchemas.HogsTopicsStopWorkBody()
    const HogsTopicsStopWorkParams = orvalSchemas.HogsTopicsStopWorkParams()
    return HogsTopicsStopWorkParams.omit({ project_id: true }).extend(HogsTopicsStopWorkBody.shape)
}

const hogsStopWork = (): ToolBase<ReturnType<typeof HogsStopWorkSchema>, Schemas.HogCommandReceipt> => ({
    name: 'hogs-stop-work',
    schema: HogsStopWorkSchema(),
    handler: async (context: Context, params: z.infer<ReturnType<typeof HogsStopWorkSchema>>) => {
        const projectId = await context.stateManager.getProjectId()
        const body: Record<string, unknown> = {}
        if (params.task !== undefined) {
            body['task'] = params.task
        }
        const result = await context.api.request<Schemas.HogCommandReceipt>({
            method: 'POST',
            path: `/api/projects/${encodeURIComponent(String(projectId))}/hogs/topics/${encodeURIComponent(String(params.id))}/work/stop/`,
            body,
        })
        return result
    },
})

const HogsTopicAddSourceSchema = () => {
    const HogsTopicsAddSourceBody = orvalSchemas.HogsTopicsAddSourceBody()
    const HogsTopicsAddSourceParams = orvalSchemas.HogsTopicsAddSourceParams()
    return HogsTopicsAddSourceParams.omit({ project_id: true }).extend(HogsTopicsAddSourceBody.shape)
}

const hogsTopicAddSource = (): ToolBase<ReturnType<typeof HogsTopicAddSourceSchema>, Schemas.HogsSource> => ({
    name: 'hogs-topic-add-source',
    schema: HogsTopicAddSourceSchema(),
    handler: async (context: Context, params: z.infer<ReturnType<typeof HogsTopicAddSourceSchema>>) => {
        const projectId = await context.stateManager.getProjectId()
        const body: Record<string, unknown> = {}
        if (params.connection !== undefined) {
            body['connection'] = params.connection
        }
        if (params.kind !== undefined) {
            body['kind'] = params.kind
        }
        if (params.key !== undefined) {
            body['key'] = params.key
        }
        if (params.label !== undefined) {
            body['label'] = params.label
        }
        const result = await context.api.request<Schemas.HogsSource>({
            method: 'POST',
            path: `/api/projects/${encodeURIComponent(String(projectId))}/hogs/topics/${encodeURIComponent(String(params.id))}/sources/`,
            body,
        })
        return result
    },
})

const HogsTopicFileReadSchema = () => {
    const HogsTopicsReadFileParams = orvalSchemas.HogsTopicsReadFileParams()
    const HogsTopicsReadFileQueryParams = orvalSchemas.HogsTopicsReadFileQueryParams()
    return HogsTopicsReadFileParams.omit({ project_id: true }).extend(HogsTopicsReadFileQueryParams.shape)
}

const hogsTopicFileRead = (): ToolBase<ReturnType<typeof HogsTopicFileReadSchema>, Schemas.HogsFileText> => ({
    name: 'hogs-topic-file-read',
    schema: HogsTopicFileReadSchema(),
    handler: async (context: Context, params: z.infer<ReturnType<typeof HogsTopicFileReadSchema>>) => {
        const projectId = await context.stateManager.getProjectId()
        const result = await context.api.request<Schemas.HogsFileText>({
            method: 'GET',
            path: `/api/projects/${encodeURIComponent(String(projectId))}/hogs/topics/${encodeURIComponent(String(params.id))}/files/`,
            query: {
                offset: params.offset,
                path: params.path,
            },
        })
        return result
    },
})

const HogsTopicFileWriteSchema = () => {
    const HogsTopicsWriteFileBody = orvalSchemas.HogsTopicsWriteFileBody()
    const HogsTopicsWriteFileParams = orvalSchemas.HogsTopicsWriteFileParams()
    return HogsTopicsWriteFileParams.omit({ project_id: true }).extend(HogsTopicsWriteFileBody.shape)
}

const hogsTopicFileWrite = (): ToolBase<ReturnType<typeof HogsTopicFileWriteSchema>, Schemas.HogsFileWritten> => ({
    name: 'hogs-topic-file-write',
    schema: HogsTopicFileWriteSchema(),
    handler: async (context: Context, params: z.infer<ReturnType<typeof HogsTopicFileWriteSchema>>) => {
        const projectId = await context.stateManager.getProjectId()
        const body: Record<string, unknown> = {}
        if (params.request_id !== undefined) {
            body['request_id'] = params.request_id
        }
        if (params.path !== undefined) {
            body['path'] = params.path
        }
        if (params.text !== undefined) {
            body['text'] = params.text
        }
        const result = await context.api.request<Schemas.HogsFileWritten>({
            method: 'POST',
            path: `/api/projects/${encodeURIComponent(String(projectId))}/hogs/topics/${encodeURIComponent(String(params.id))}/files/write/`,
            body,
        })
        return result
    },
})

export const GENERATED_TOOLS: Record<string, () => ToolBase<ZodObjectAny>> = {
    'hogs-report-next-step': hogsReportNextStep,
    'hogs-task-start': hogsTaskStart,
    'hogs-task-wait': hogsTaskWait,
    'hogs-topic-list': hogsTopicList,
    'hogs-topic-get': hogsTopicGet,
    'hogs-scout-create': hogsScoutCreate,
    'hogs-scout-set-enabled': hogsScoutSetEnabled,
    'hogs-routine-bind': hogsRoutineBind,
    'hogs-topic-add-context': hogsTopicAddContext,
    'hogs-topic-edit': hogsTopicEdit,
    'hogs-proposal-respond': hogsProposalRespond,
    'hogs-need-respond': hogsNeedRespond,
    'hogs-need-withdraw': hogsNeedWithdraw,
    'hogs-stop-work': hogsStopWork,
    'hogs-topic-add-source': hogsTopicAddSource,
    'hogs-topic-file-read': hogsTopicFileRead,
    'hogs-topic-file-write': hogsTopicFileWrite,
}
