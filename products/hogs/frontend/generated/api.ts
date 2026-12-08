import { apiMutator } from '../../../../frontend/src/lib/api-orval-mutator'
/**
 * Auto-generated from the Django backend OpenAPI schema.
 * To modify these types, update the Django serializers or views, then run:
 *   hogli build:openapi
 * Questions or issues? #team-devex on Slack
 *
 * PostHog API - generated
 * OpenAPI spec version: 1.0.0
 */
import type {
    HogArtifactApi,
    HogBudgetApi,
    HogChangesApi,
    HogChatEditApi,
    HogChatModelChoiceApi,
    HogChatModelsApi,
    HogCommandReceiptApi,
    HogCommandsRequestApi,
    HogCommandsResponseApi,
    HogNeedResponseApi,
    HogNeedWithdrawApi,
    HogProposalResponseApi,
    HogReportNextStepApi,
    HogReportStepReceiptApi,
    HogSnapshotApi,
    HogStopApi,
    HogStopWorkApi,
    HogTaskConversationApi,
    HogTaskMessageApi,
    HogsContextAddApi,
    HogsContextApi,
    HogsConversationBindingApi,
    HogsFileTextApi,
    HogsFileWriteApi,
    HogsFileWrittenApi,
    HogsRoutineApi,
    HogsRoutineBindApi,
    HogsScoutApi,
    HogsScoutCreateApi,
    HogsScoutStatusApi,
    HogsSourceAddApi,
    HogsSourceApi,
    HogsTaskStartApi,
    HogsTaskStartOutcomeApi,
    HogsTaskWaitApi,
    HogsTaskWaitResultApi,
    HogsTopicApi,
    HogsTopicDetailsApi,
    HogsTopicsListParams,
    HogsTopicsReadFileParams,
    HogsTopicsRetrieveParams,
    HogsV1ChangesParams,
    HogsV1FileReadParams,
    HogsV1SourcesPosthogParams,
    HogsV1SourcesServerSearchParams,
    PaginatedHogsTopicListApi,
    RoutineDetailsApi,
    ServerSearchApi,
    SourceCandidateApi,
    SourceProviderApi,
    SourceServerApi,
} from './api.schemas'

// https://stackoverflow.com/questions/49579094/typescript-conditional-types-filter-out-readonly-properties-pick-only-requir/49579497#49579497
type IfEquals<X, Y, A = X, B = never> = (<T>() => T extends X ? 1 : 2) extends <T>() => T extends Y ? 1 : 2 ? A : B

type WritableKeys<T> = {
    [P in keyof T]-?: IfEquals<{ [Q in P]: T[P] }, { -readonly [Q in P]: T[P] }, P>
}[keyof T]

type UnionToIntersection<U> = (U extends any ? (k: U) => void : never) extends (k: infer I) => void ? I : never
type DistributeReadOnlyOverUnions<T> = T extends any ? NonReadonly<T> : never

type Writable<T> = Pick<T, WritableKeys<T>>
type NonReadonly<T> = [T] extends [UnionToIntersection<T>]
    ? {
          [P in keyof Writable<T>]: T[P] extends object ? NonReadonly<NonNullable<T[P]>> : T[P]
      }
    : DistributeReadOnlyOverUnions<T>

export const getHogsTopicsListUrl = (projectId: string, params?: HogsTopicsListParams) => {
    const normalizedParams = new URLSearchParams()

    Object.entries(params || {}).forEach(([key, value]) => {
        if (value !== undefined) {
            normalizedParams.append(key, value === null ? 'null' : String(value))
        }
    })

    const stringifiedParams = normalizedParams.toString()

    return stringifiedParams.length > 0
        ? `/api/projects/${projectId}/hogs/topics/?${stringifiedParams}`
        : `/api/projects/${projectId}/hogs/topics/`
}

export const hogsTopicsList = async (
    projectId: string,
    params?: HogsTopicsListParams,
    options?: RequestInit
): Promise<PaginatedHogsTopicListApi> => {
    return apiMutator<PaginatedHogsTopicListApi>(getHogsTopicsListUrl(projectId, params), {
        ...options,
        method: 'GET',
    })
}

export const getHogsTopicsCreateUrl = (projectId: string) => {
    return `/api/projects/${projectId}/hogs/topics/`
}

export const hogsTopicsCreate = async (
    projectId: string,
    hogsTopicApi: NonReadonly<HogsTopicApi>,
    options?: RequestInit
): Promise<HogsTopicApi> => {
    return apiMutator<HogsTopicApi>(getHogsTopicsCreateUrl(projectId), {
        ...options,
        method: 'POST',
        headers: { 'Content-Type': 'application/json', ...options?.headers },
        body: JSON.stringify(hogsTopicApi),
    })
}

export const getHogsTopicsRetrieveUrl = (projectId: string, id: string, params?: HogsTopicsRetrieveParams) => {
    const normalizedParams = new URLSearchParams()

    Object.entries(params || {}).forEach(([key, value]) => {
        if (value !== undefined) {
            normalizedParams.append(key, value === null ? 'null' : String(value))
        }
    })

    const stringifiedParams = normalizedParams.toString()

    return stringifiedParams.length > 0
        ? `/api/projects/${projectId}/hogs/topics/${id}/?${stringifiedParams}`
        : `/api/projects/${projectId}/hogs/topics/${id}/`
}

export const hogsTopicsRetrieve = async (
    projectId: string,
    id: string,
    params?: HogsTopicsRetrieveParams,
    options?: RequestInit
): Promise<HogsTopicDetailsApi> => {
    return apiMutator<HogsTopicDetailsApi>(getHogsTopicsRetrieveUrl(projectId, id, params), {
        ...options,
        method: 'GET',
    })
}

export const getHogsTopicsAddContextUrl = (projectId: string, id: string) => {
    return `/api/projects/${projectId}/hogs/topics/${id}/context/`
}

export const hogsTopicsAddContext = async (
    projectId: string,
    id: string,
    hogsContextAddApi: HogsContextAddApi,
    options?: RequestInit
): Promise<HogsContextApi> => {
    return apiMutator<HogsContextApi>(getHogsTopicsAddContextUrl(projectId, id), {
        ...options,
        method: 'POST',
        headers: { 'Content-Type': 'application/json', ...options?.headers },
        body: JSON.stringify(hogsContextAddApi),
    })
}

export const getHogsTopicsEditInChatUrl = (projectId: string, id: string) => {
    return `/api/projects/${projectId}/hogs/topics/${id}/context/edit/`
}

export const hogsTopicsEditInChat = async (
    projectId: string,
    id: string,
    hogChatEditApi: HogChatEditApi,
    options?: RequestInit
): Promise<HogCommandReceiptApi> => {
    return apiMutator<HogCommandReceiptApi>(getHogsTopicsEditInChatUrl(projectId, id), {
        ...options,
        method: 'POST',
        headers: { 'Content-Type': 'application/json', ...options?.headers },
        body: JSON.stringify(hogChatEditApi),
    })
}

export const getHogsTopicsConversationCreateUrl = (projectId: string, id: string) => {
    return `/api/projects/${projectId}/hogs/topics/${id}/conversation/`
}

export const hogsTopicsConversationCreate = async (
    projectId: string,
    id: string,
    hogsConversationBindingApi: HogsConversationBindingApi,
    options?: RequestInit
): Promise<HogsTopicApi> => {
    return apiMutator<HogsTopicApi>(getHogsTopicsConversationCreateUrl(projectId, id), {
        ...options,
        method: 'POST',
        headers: { 'Content-Type': 'application/json', ...options?.headers },
        body: JSON.stringify(hogsConversationBindingApi),
    })
}

export const getHogsTopicsReadFileUrl = (projectId: string, id: string, params: HogsTopicsReadFileParams) => {
    const normalizedParams = new URLSearchParams()

    Object.entries(params || {}).forEach(([key, value]) => {
        if (value !== undefined) {
            normalizedParams.append(key, value === null ? 'null' : String(value))
        }
    })

    const stringifiedParams = normalizedParams.toString()

    return stringifiedParams.length > 0
        ? `/api/projects/${projectId}/hogs/topics/${id}/files/?${stringifiedParams}`
        : `/api/projects/${projectId}/hogs/topics/${id}/files/`
}

export const hogsTopicsReadFile = async (
    projectId: string,
    id: string,
    params: HogsTopicsReadFileParams,
    options?: RequestInit
): Promise<HogsFileTextApi> => {
    return apiMutator<HogsFileTextApi>(getHogsTopicsReadFileUrl(projectId, id, params), {
        ...options,
        method: 'GET',
    })
}

export const getHogsTopicsWriteFileUrl = (projectId: string, id: string) => {
    return `/api/projects/${projectId}/hogs/topics/${id}/files/write/`
}

export const hogsTopicsWriteFile = async (
    projectId: string,
    id: string,
    hogsFileWriteApi: HogsFileWriteApi,
    options?: RequestInit
): Promise<HogsFileWrittenApi> => {
    return apiMutator<HogsFileWrittenApi>(getHogsTopicsWriteFileUrl(projectId, id), {
        ...options,
        method: 'POST',
        headers: { 'Content-Type': 'application/json', ...options?.headers },
        body: JSON.stringify(hogsFileWriteApi),
    })
}

export const getHogsTopicsRespondToNeedUrl = (projectId: string, id: string) => {
    return `/api/projects/${projectId}/hogs/topics/${id}/needs/respond/`
}

export const hogsTopicsRespondToNeed = async (
    projectId: string,
    id: string,
    hogNeedResponseApi: HogNeedResponseApi,
    options?: RequestInit
): Promise<HogCommandReceiptApi> => {
    return apiMutator<HogCommandReceiptApi>(getHogsTopicsRespondToNeedUrl(projectId, id), {
        ...options,
        method: 'POST',
        headers: { 'Content-Type': 'application/json', ...options?.headers },
        body: JSON.stringify(hogNeedResponseApi),
    })
}

export const getHogsTopicsWithdrawNeedUrl = (projectId: string, id: string) => {
    return `/api/projects/${projectId}/hogs/topics/${id}/needs/withdraw/`
}

export const hogsTopicsWithdrawNeed = async (
    projectId: string,
    id: string,
    hogNeedWithdrawApi: HogNeedWithdrawApi,
    options?: RequestInit
): Promise<HogCommandReceiptApi> => {
    return apiMutator<HogCommandReceiptApi>(getHogsTopicsWithdrawNeedUrl(projectId, id), {
        ...options,
        method: 'POST',
        headers: { 'Content-Type': 'application/json', ...options?.headers },
        body: JSON.stringify(hogNeedWithdrawApi),
    })
}

export const getHogsTopicsRespondToProposalUrl = (projectId: string, id: string) => {
    return `/api/projects/${projectId}/hogs/topics/${id}/proposals/respond/`
}

export const hogsTopicsRespondToProposal = async (
    projectId: string,
    id: string,
    hogProposalResponseApi: HogProposalResponseApi,
    options?: RequestInit
): Promise<HogCommandReceiptApi> => {
    return apiMutator<HogCommandReceiptApi>(getHogsTopicsRespondToProposalUrl(projectId, id), {
        ...options,
        method: 'POST',
        headers: { 'Content-Type': 'application/json', ...options?.headers },
        body: JSON.stringify(hogProposalResponseApi),
    })
}

export const getHogsTopicsReportNextStepUrl = (projectId: string, id: string) => {
    return `/api/projects/${projectId}/hogs/topics/${id}/reports/next-step/`
}

export const hogsTopicsReportNextStep = async (
    projectId: string,
    id: string,
    hogReportNextStepApi: HogReportNextStepApi,
    options?: RequestInit
): Promise<HogReportStepReceiptApi> => {
    return apiMutator<HogReportStepReceiptApi>(getHogsTopicsReportNextStepUrl(projectId, id), {
        ...options,
        method: 'POST',
        headers: { 'Content-Type': 'application/json', ...options?.headers },
        body: JSON.stringify(hogReportNextStepApi),
    })
}

export const getHogsTopicsBindRoutineUrl = (projectId: string, id: string) => {
    return `/api/projects/${projectId}/hogs/topics/${id}/routines/`
}

export const hogsTopicsBindRoutine = async (
    projectId: string,
    id: string,
    hogsRoutineBindApi: HogsRoutineBindApi,
    options?: RequestInit
): Promise<HogsRoutineApi> => {
    return apiMutator<HogsRoutineApi>(getHogsTopicsBindRoutineUrl(projectId, id), {
        ...options,
        method: 'POST',
        headers: { 'Content-Type': 'application/json', ...options?.headers },
        body: JSON.stringify(hogsRoutineBindApi),
    })
}

export const getHogsTopicsSetScoutEnabledUrl = (projectId: string, id: string) => {
    return `/api/projects/${projectId}/hogs/topics/${id}/scout_status/`
}

export const hogsTopicsSetScoutEnabled = async (
    projectId: string,
    id: string,
    hogsScoutStatusApi: HogsScoutStatusApi,
    options?: RequestInit
): Promise<HogsScoutApi> => {
    return apiMutator<HogsScoutApi>(getHogsTopicsSetScoutEnabledUrl(projectId, id), {
        ...options,
        method: 'POST',
        headers: { 'Content-Type': 'application/json', ...options?.headers },
        body: JSON.stringify(hogsScoutStatusApi),
    })
}

export const getHogsTopicsCreateScoutUrl = (projectId: string, id: string) => {
    return `/api/projects/${projectId}/hogs/topics/${id}/scouts/`
}

export const hogsTopicsCreateScout = async (
    projectId: string,
    id: string,
    hogsScoutCreateApi: HogsScoutCreateApi,
    options?: RequestInit
): Promise<HogsScoutApi> => {
    return apiMutator<HogsScoutApi>(getHogsTopicsCreateScoutUrl(projectId, id), {
        ...options,
        method: 'POST',
        headers: { 'Content-Type': 'application/json', ...options?.headers },
        body: JSON.stringify(hogsScoutCreateApi),
    })
}

export const getHogsTopicsSetScoutEnabledFromChatUrl = (projectId: string, id: string) => {
    return `/api/projects/${projectId}/hogs/topics/${id}/scouts/status/`
}

export const hogsTopicsSetScoutEnabledFromChat = async (
    projectId: string,
    id: string,
    hogsScoutStatusApi: HogsScoutStatusApi,
    options?: RequestInit
): Promise<HogsScoutApi> => {
    return apiMutator<HogsScoutApi>(getHogsTopicsSetScoutEnabledFromChatUrl(projectId, id), {
        ...options,
        method: 'POST',
        headers: { 'Content-Type': 'application/json', ...options?.headers },
        body: JSON.stringify(hogsScoutStatusApi),
    })
}

export const getHogsTopicsAddSourceUrl = (projectId: string, id: string) => {
    return `/api/projects/${projectId}/hogs/topics/${id}/sources/`
}

export const hogsTopicsAddSource = async (
    projectId: string,
    id: string,
    hogsSourceAddApi: HogsSourceAddApi,
    options?: RequestInit
): Promise<HogsSourceApi> => {
    return apiMutator<HogsSourceApi>(getHogsTopicsAddSourceUrl(projectId, id), {
        ...options,
        method: 'POST',
        headers: { 'Content-Type': 'application/json', ...options?.headers },
        body: JSON.stringify(hogsSourceAddApi),
    })
}

export const getHogsTopicsStartTaskUrl = (projectId: string, id: string) => {
    return `/api/projects/${projectId}/hogs/topics/${id}/tasks/start/`
}

export const hogsTopicsStartTask = async (
    projectId: string,
    id: string,
    hogsTaskStartApi: HogsTaskStartApi,
    options?: RequestInit
): Promise<HogsTaskStartOutcomeApi> => {
    return apiMutator<HogsTaskStartOutcomeApi>(getHogsTopicsStartTaskUrl(projectId, id), {
        ...options,
        method: 'POST',
        headers: { 'Content-Type': 'application/json', ...options?.headers },
        body: JSON.stringify(hogsTaskStartApi),
    })
}

export const getHogsTopicsWaitTasksUrl = (projectId: string, id: string) => {
    return `/api/projects/${projectId}/hogs/topics/${id}/tasks/wait/`
}

export const hogsTopicsWaitTasks = async (
    projectId: string,
    id: string,
    hogsTaskWaitApi: HogsTaskWaitApi,
    options?: RequestInit
): Promise<HogsTaskWaitResultApi> => {
    return apiMutator<HogsTaskWaitResultApi>(getHogsTopicsWaitTasksUrl(projectId, id), {
        ...options,
        method: 'POST',
        headers: { 'Content-Type': 'application/json', ...options?.headers },
        body: JSON.stringify(hogsTaskWaitApi),
    })
}

export const getHogsTopicsStopWorkUrl = (projectId: string, id: string) => {
    return `/api/projects/${projectId}/hogs/topics/${id}/work/stop/`
}

export const hogsTopicsStopWork = async (
    projectId: string,
    id: string,
    hogStopWorkApi?: HogStopWorkApi,
    options?: RequestInit
): Promise<HogCommandReceiptApi> => {
    return apiMutator<HogCommandReceiptApi>(getHogsTopicsStopWorkUrl(projectId, id), {
        ...options,
        method: 'POST',
        headers: { 'Content-Type': 'application/json', ...options?.headers },
        body: JSON.stringify(hogStopWorkApi),
    })
}

export const getHogsV1ChangesUrl = (projectId: string, params?: HogsV1ChangesParams) => {
    const normalizedParams = new URLSearchParams()

    Object.entries(params || {}).forEach(([key, value]) => {
        if (value !== undefined) {
            normalizedParams.append(key, value === null ? 'null' : String(value))
        }
    })

    const stringifiedParams = normalizedParams.toString()

    return stringifiedParams.length > 0
        ? `/api/projects/${projectId}/hogs/v1/changes/?${stringifiedParams}`
        : `/api/projects/${projectId}/hogs/v1/changes/`
}

/**
 * Return the Hogs that changed after the cursor. Repeat with the returned cursor while more is true.
 * @summary List Hog changes
 */
export const hogsV1Changes = async (
    projectId: string,
    params?: HogsV1ChangesParams,
    options?: RequestInit
): Promise<HogChangesApi> => {
    return apiMutator<HogChangesApi>(getHogsV1ChangesUrl(projectId, params), {
        ...options,
        method: 'GET',
    })
}

export const getHogsV1CommandsUrl = (projectId: string) => {
    return `/api/projects/${projectId}/hogs/v1/commands/`
}

/**
 * Apply up to 64 commands in order. Reuse a command ID to retry it; an applied ID is not applied twice.
 * @summary Apply Hog commands
 */
export const hogsV1Commands = async (
    projectId: string,
    hogCommandsRequestApi: HogCommandsRequestApi,
    options?: RequestInit
): Promise<HogCommandsResponseApi> => {
    return apiMutator<HogCommandsResponseApi>(getHogsV1CommandsUrl(projectId), {
        ...options,
        method: 'POST',
        headers: { 'Content-Type': 'application/json', ...options?.headers },
        body: JSON.stringify(hogCommandsRequestApi),
    })
}

export const getHogsV1RoutineUrl = (projectId: string, topicId: string, routine: string) => {
    return `/api/projects/${projectId}/hogs/v1/routines/${topicId}/${routine}/`
}

/**
 * @summary Get routine details
 */
export const hogsV1Routine = async (
    projectId: string,
    topicId: string,
    routine: string,
    options?: RequestInit
): Promise<RoutineDetailsApi> => {
    return apiMutator<RoutineDetailsApi>(getHogsV1RoutineUrl(projectId, topicId, routine), {
        ...options,
        method: 'GET',
    })
}

export const getHogsV1SourcesPosthogUrl = (projectId: string, params?: HogsV1SourcesPosthogParams) => {
    const normalizedParams = new URLSearchParams()

    Object.entries(params || {}).forEach(([key, value]) => {
        if (value !== undefined) {
            normalizedParams.append(key, value === null ? 'null' : String(value))
        }
    })

    const stringifiedParams = normalizedParams.toString()

    return stringifiedParams.length > 0
        ? `/api/projects/${projectId}/hogs/v1/sources/posthog/?${stringifiedParams}`
        : `/api/projects/${projectId}/hogs/v1/sources/posthog/`
}

/**
 * Search dashboards, insights and other PostHog entities. Returns nothing without a query or kinds.
 * @summary Search PostHog sources
 */
export const hogsV1SourcesPosthog = async (
    projectId: string,
    params?: HogsV1SourcesPosthogParams,
    options?: RequestInit
): Promise<SourceCandidateApi[]> => {
    return apiMutator<SourceCandidateApi[]>(getHogsV1SourcesPosthogUrl(projectId, params), {
        ...options,
        method: 'GET',
    })
}

export const getHogsV1SourcesProvidersUrl = (projectId: string) => {
    return `/api/projects/${projectId}/hogs/v1/sources/providers/`
}

/**
 * @summary List source integrations
 */
export const hogsV1SourcesProviders = async (
    projectId: string,
    options?: RequestInit
): Promise<SourceProviderApi[]> => {
    return apiMutator<SourceProviderApi[]>(getHogsV1SourcesProvidersUrl(projectId), {
        ...options,
        method: 'GET',
    })
}

export const getHogsV1SourcesProviderUrl = (projectId: string, integrationId: string) => {
    return `/api/projects/${projectId}/hogs/v1/sources/providers/${integrationId}/`
}

/**
 * @summary List the sources of an integration
 */
export const hogsV1SourcesProvider = async (
    projectId: string,
    integrationId: string,
    options?: RequestInit
): Promise<SourceCandidateApi[]> => {
    return apiMutator<SourceCandidateApi[]>(getHogsV1SourcesProviderUrl(projectId, integrationId), {
        ...options,
        method: 'GET',
    })
}

export const getHogsV1SourcesServersUrl = (projectId: string) => {
    return `/api/projects/${projectId}/hogs/v1/sources/servers/`
}

/**
 * @summary List connected apps
 */
export const hogsV1SourcesServers = async (projectId: string, options?: RequestInit): Promise<SourceServerApi[]> => {
    return apiMutator<SourceServerApi[]>(getHogsV1SourcesServersUrl(projectId), {
        ...options,
        method: 'GET',
    })
}

export const getHogsV1SourcesServerSearchUrl = (
    projectId: string,
    host: string,
    params?: HogsV1SourcesServerSearchParams
) => {
    const normalizedParams = new URLSearchParams()

    Object.entries(params || {}).forEach(([key, value]) => {
        if (value !== undefined) {
            normalizedParams.append(key, value === null ? 'null' : String(value))
        }
    })

    const stringifiedParams = normalizedParams.toString()

    return stringifiedParams.length > 0
        ? `/api/projects/${projectId}/hogs/v1/sources/servers/${host}/?${stringifiedParams}`
        : `/api/projects/${projectId}/hogs/v1/sources/servers/${host}/`
}

/**
 * @summary Search a connected app
 */
export const hogsV1SourcesServerSearch = async (
    projectId: string,
    host: string,
    params?: HogsV1SourcesServerSearchParams,
    options?: RequestInit
): Promise<ServerSearchApi> => {
    return apiMutator<ServerSearchApi>(getHogsV1SourcesServerSearchUrl(projectId, host, params), {
        ...options,
        method: 'GET',
    })
}

export const getHogsV1TopicUrl = (projectId: string, topicId: string) => {
    return `/api/projects/${projectId}/hogs/v1/topics/${topicId}/`
}

/**
 * @summary Get a Hog
 */
export const hogsV1Topic = async (
    projectId: string,
    topicId: string,
    options?: RequestInit
): Promise<HogSnapshotApi> => {
    return apiMutator<HogSnapshotApi>(getHogsV1TopicUrl(projectId, topicId), {
        ...options,
        method: 'GET',
    })
}

export const getHogsV1ArtifactsUrl = (projectId: string, topicId: string) => {
    return `/api/projects/${projectId}/hogs/v1/topics/${topicId}/artifacts/`
}

/**
 * @summary List task files
 */
export const hogsV1Artifacts = async (
    projectId: string,
    topicId: string,
    options?: RequestInit
): Promise<HogArtifactApi[]> => {
    return apiMutator<HogArtifactApi[]>(getHogsV1ArtifactsUrl(projectId, topicId), {
        ...options,
        method: 'GET',
    })
}

export const getHogsV1ArtifactReadUrl = (
    projectId: string,
    topicId: string,
    itemId: string,
    runId: string,
    artifactId: string
) => {
    return `/api/projects/${projectId}/hogs/v1/topics/${topicId}/artifacts/${itemId}/${runId}/${artifactId}/`
}

/**
 * @summary Download a task file
 */
export const hogsV1ArtifactRead = async (
    projectId: string,
    topicId: string,
    itemId: string,
    runId: string,
    artifactId: string,
    options?: RequestInit
): Promise<Blob> => {
    return apiMutator<Blob>(getHogsV1ArtifactReadUrl(projectId, topicId, itemId, runId, artifactId), {
        ...options,
        method: 'GET',
    })
}

export const getHogsV1TopicBudgetUrl = (projectId: string, topicId: string) => {
    return `/api/projects/${projectId}/hogs/v1/topics/${topicId}/budget/`
}

export const hogsV1TopicBudget = async (
    projectId: string,
    topicId: string,
    options?: RequestInit
): Promise<HogBudgetApi> => {
    return apiMutator<HogBudgetApi>(getHogsV1TopicBudgetUrl(projectId, topicId), {
        ...options,
        method: 'GET',
    })
}

export const getHogsV1FilesUrl = (projectId: string, topicId: string) => {
    return `/api/projects/${projectId}/hogs/v1/topics/${topicId}/files/`
}

/**
 * @summary List Hog files
 */
export const hogsV1Files = async (projectId: string, topicId: string, options?: RequestInit): Promise<string[]> => {
    return apiMutator<string[]>(getHogsV1FilesUrl(projectId, topicId), {
        ...options,
        method: 'GET',
    })
}

export const getHogsV1FileReadUrl = (
    projectId: string,
    topicId: string,
    path: string,
    params?: HogsV1FileReadParams
) => {
    const normalizedParams = new URLSearchParams()

    Object.entries(params || {}).forEach(([key, value]) => {
        if (value !== undefined) {
            normalizedParams.append(key, value === null ? 'null' : String(value))
        }
    })

    const stringifiedParams = normalizedParams.toString()

    return stringifiedParams.length > 0
        ? `/api/projects/${projectId}/hogs/v1/topics/${topicId}/files/${path}/?${stringifiedParams}`
        : `/api/projects/${projectId}/hogs/v1/topics/${topicId}/files/${path}/`
}

/**
 * @summary Read a Hog file
 */
export const hogsV1FileRead = async (
    projectId: string,
    topicId: string,
    path: string,
    params?: HogsV1FileReadParams,
    options?: RequestInit
): Promise<Blob> => {
    return apiMutator<Blob>(getHogsV1FileReadUrl(projectId, topicId, path, params), {
        ...options,
        method: 'GET',
    })
}

export const getHogsV1FileWriteUrl = (projectId: string, topicId: string, path: string) => {
    return `/api/projects/${projectId}/hogs/v1/topics/${topicId}/files/${path}/`
}

/**
 * Write up to 16 MiB. The response holds the saved contents.
 * @summary Write a Hog file
 */
export const hogsV1FileWrite = async (
    projectId: string,
    topicId: string,
    path: string,
    hogsV1FileWriteBody?: Blob,
    options?: RequestInit
): Promise<Blob> => {
    return apiMutator<Blob>(getHogsV1FileWriteUrl(projectId, topicId, path), {
        ...options,
        method: 'PUT',
        headers: { 'Content-Type': 'application/octet-stream', ...options?.headers },
        body: hogsV1FileWriteBody,
    })
}

export const getHogsV1ModelsUrl = (projectId: string, topicId: string) => {
    return `/api/projects/${projectId}/hogs/v1/topics/${topicId}/models/`
}

/**
 * @summary List chat models
 */
export const hogsV1Models = async (
    projectId: string,
    topicId: string,
    options?: RequestInit
): Promise<HogChatModelsApi> => {
    return apiMutator<HogChatModelsApi>(getHogsV1ModelsUrl(projectId, topicId), {
        ...options,
        method: 'GET',
    })
}

export const getHogsV1ModelsChooseUrl = (projectId: string, topicId: string) => {
    return `/api/projects/${projectId}/hogs/v1/topics/${topicId}/models/`
}

/**
 * @summary Choose the chat model
 */
export const hogsV1ModelsChoose = async (
    projectId: string,
    topicId: string,
    hogChatModelChoiceApi?: HogChatModelChoiceApi,
    options?: RequestInit
): Promise<HogChatModelsApi> => {
    return apiMutator<HogChatModelsApi>(getHogsV1ModelsChooseUrl(projectId, topicId), {
        ...options,
        method: 'PUT',
        headers: { 'Content-Type': 'application/json', ...options?.headers },
        body: JSON.stringify(hogChatModelChoiceApi),
    })
}

export const getHogsV1TaskConversationUrl = (projectId: string, topicId: string, itemId: string) => {
    return `/api/projects/${projectId}/hogs/v1/topics/${topicId}/tasks/${itemId}/conversation/`
}

/**
 * item_id is a task ID, or the ID of a chat thread for its reply runs.
 * @summary Get the runs of a task or chat reply
 */
export const hogsV1TaskConversation = async (
    projectId: string,
    topicId: string,
    itemId: string,
    options?: RequestInit
): Promise<HogTaskConversationApi> => {
    return apiMutator<HogTaskConversationApi>(getHogsV1TaskConversationUrl(projectId, topicId, itemId), {
        ...options,
        method: 'GET',
    })
}

export const getHogsV1TaskMessageUrl = (projectId: string, topicId: string, itemId: string) => {
    return `/api/projects/${projectId}/hogs/v1/topics/${topicId}/tasks/${itemId}/messages/`
}

/**
 * @summary Send a follow-up to a task
 */
export const hogsV1TaskMessage = async (
    projectId: string,
    topicId: string,
    itemId: string,
    hogTaskMessageApi: HogTaskMessageApi,
    options?: RequestInit
): Promise<void> => {
    return apiMutator<void>(getHogsV1TaskMessageUrl(projectId, topicId, itemId), {
        ...options,
        method: 'POST',
        headers: { 'Content-Type': 'application/json', ...options?.headers },
        body: JSON.stringify(hogTaskMessageApi),
    })
}

export const getHogsV1StopThreadUrl = (projectId: string, topicId: string, threadId: string) => {
    return `/api/projects/${projectId}/hogs/v1/topics/${topicId}/threads/${threadId}/stop/`
}

/**
 * @summary Stop a chat reply
 */
export const hogsV1StopThread = async (
    projectId: string,
    topicId: string,
    threadId: string,
    options?: RequestInit
): Promise<HogStopApi> => {
    return apiMutator<HogStopApi>(getHogsV1StopThreadUrl(projectId, topicId, threadId), {
        ...options,
        method: 'POST',
    })
}
