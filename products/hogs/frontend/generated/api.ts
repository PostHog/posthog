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
    HogsTaskAnswerApi,
    HogsTaskStartApi,
    HogsTaskStartOutcomeApi,
    HogsTaskStartResultApi,
    HogsTaskWaitApi,
    HogsTaskWaitResultApi,
    HogsTopicApi,
    HogsTopicDetailsApi,
    HogsTopicsListParams,
    HogsTopicsReadFileParams,
    HogsTopicsRetrieveParams,
    PaginatedHogsTopicListApi,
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

export const getHogsTopicsAnswerTaskUrl = (projectId: string, id: string) => {
    return `/api/projects/${projectId}/hogs/topics/${id}/tasks/answer/`
}

export const hogsTopicsAnswerTask = async (
    projectId: string,
    id: string,
    hogsTaskAnswerApi: HogsTaskAnswerApi,
    options?: RequestInit
): Promise<HogsTaskStartResultApi> => {
    return apiMutator<HogsTaskStartResultApi>(getHogsTopicsAnswerTaskUrl(projectId, id), {
        ...options,
        method: 'POST',
        headers: { 'Content-Type': 'application/json', ...options?.headers },
        body: JSON.stringify(hogsTaskAnswerApi),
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
