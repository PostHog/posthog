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
    PaginatedSessionRecordingExternalRefListApi,
    PaginatedSessionRecordingPlaylistListApi,
    PatchedSessionRecordingApi,
    PatchedSessionRecordingExternalRefApi,
    PatchedSessionRecordingPlaylistApi,
    SessionRecordingApi,
    SessionRecordingBulkDeleteRequestApi,
    SessionRecordingBulkDeleteResponseApi,
    SessionRecordingConsoleLogsResponseApi,
    SessionRecordingExternalRefApi,
    SessionRecordingExternalReferencesListParams,
    SessionRecordingListResponseApi,
    SessionRecordingPlaylistApi,
    SessionRecordingPlaylistsListParams,
    SessionRecordingsConsoleLogsRetrieveParams,
    SessionRecordingsListParams,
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

export const getSessionRecordingExternalReferencesListUrl = (
    projectId: string,
    params?: SessionRecordingExternalReferencesListParams
) => {
    const normalizedParams = new URLSearchParams()

    Object.entries(params || {}).forEach(([key, value]) => {
        if (value !== undefined) {
            normalizedParams.append(key, value === null ? 'null' : String(value))
        }
    })

    const stringifiedParams = normalizedParams.toString()

    return stringifiedParams.length > 0
        ? `/api/projects/${projectId}/session_recording_external_references/?${stringifiedParams}`
        : `/api/projects/${projectId}/session_recording_external_references/`
}

/**
 * ViewSet for managing external references to session recordings.
 * Supports creating issues in Linear, GitHub, and Gitlab from session replays.
 */
export const sessionRecordingExternalReferencesList = async (
    projectId: string,
    params?: SessionRecordingExternalReferencesListParams,
    options?: RequestInit
): Promise<PaginatedSessionRecordingExternalRefListApi> => {
    return apiMutator<PaginatedSessionRecordingExternalRefListApi>(
        getSessionRecordingExternalReferencesListUrl(projectId, params),
        {
            ...options,
            method: 'GET',
        }
    )
}

export const getSessionRecordingExternalReferencesCreateUrl = (projectId: string) => {
    return `/api/projects/${projectId}/session_recording_external_references/`
}

/**
 * ViewSet for managing external references to session recordings.
 * Supports creating issues in Linear, GitHub, and Gitlab from session replays.
 */
export const sessionRecordingExternalReferencesCreate = async (
    projectId: string,
    sessionRecordingExternalRefApi: NonReadonly<SessionRecordingExternalRefApi>,
    options?: RequestInit
): Promise<SessionRecordingExternalRefApi> => {
    return apiMutator<SessionRecordingExternalRefApi>(getSessionRecordingExternalReferencesCreateUrl(projectId), {
        ...options,
        method: 'POST',
        headers: { 'Content-Type': 'application/json', ...options?.headers },
        body: JSON.stringify(sessionRecordingExternalRefApi),
    })
}

export const getSessionRecordingExternalReferencesRetrieveUrl = (projectId: string, id: string) => {
    return `/api/projects/${projectId}/session_recording_external_references/${id}/`
}

/**
 * ViewSet for managing external references to session recordings.
 * Supports creating issues in Linear, GitHub, and Gitlab from session replays.
 */
export const sessionRecordingExternalReferencesRetrieve = async (
    projectId: string,
    id: string,
    options?: RequestInit
): Promise<SessionRecordingExternalRefApi> => {
    return apiMutator<SessionRecordingExternalRefApi>(getSessionRecordingExternalReferencesRetrieveUrl(projectId, id), {
        ...options,
        method: 'GET',
    })
}

export const getSessionRecordingExternalReferencesUpdateUrl = (projectId: string, id: string) => {
    return `/api/projects/${projectId}/session_recording_external_references/${id}/`
}

/**
 * ViewSet for managing external references to session recordings.
 * Supports creating issues in Linear, GitHub, and Gitlab from session replays.
 */
export const sessionRecordingExternalReferencesUpdate = async (
    projectId: string,
    id: string,
    sessionRecordingExternalRefApi: NonReadonly<SessionRecordingExternalRefApi>,
    options?: RequestInit
): Promise<SessionRecordingExternalRefApi> => {
    return apiMutator<SessionRecordingExternalRefApi>(getSessionRecordingExternalReferencesUpdateUrl(projectId, id), {
        ...options,
        method: 'PUT',
        headers: { 'Content-Type': 'application/json', ...options?.headers },
        body: JSON.stringify(sessionRecordingExternalRefApi),
    })
}

export const getSessionRecordingExternalReferencesPartialUpdateUrl = (projectId: string, id: string) => {
    return `/api/projects/${projectId}/session_recording_external_references/${id}/`
}

/**
 * ViewSet for managing external references to session recordings.
 * Supports creating issues in Linear, GitHub, and Gitlab from session replays.
 */
export const sessionRecordingExternalReferencesPartialUpdate = async (
    projectId: string,
    id: string,
    patchedSessionRecordingExternalRefApi?: NonReadonly<PatchedSessionRecordingExternalRefApi>,
    options?: RequestInit
): Promise<SessionRecordingExternalRefApi> => {
    return apiMutator<SessionRecordingExternalRefApi>(
        getSessionRecordingExternalReferencesPartialUpdateUrl(projectId, id),
        {
            ...options,
            method: 'PATCH',
            headers: { 'Content-Type': 'application/json', ...options?.headers },
            body: JSON.stringify(patchedSessionRecordingExternalRefApi),
        }
    )
}

export const getSessionRecordingExternalReferencesDestroyUrl = (projectId: string, id: string) => {
    return `/api/projects/${projectId}/session_recording_external_references/${id}/`
}

/**
 * Hard delete of this model is not allowed. Use a patch API call to set "deleted" to true
 */
export const sessionRecordingExternalReferencesDestroy = async (
    projectId: string,
    id: string,
    options?: RequestInit
): Promise<unknown> => {
    return apiMutator<unknown>(getSessionRecordingExternalReferencesDestroyUrl(projectId, id), {
        ...options,
        method: 'DELETE',
    })
}

export const getSessionRecordingPlaylistsListUrl = (
    projectId: string,
    params?: SessionRecordingPlaylistsListParams
) => {
    const normalizedParams = new URLSearchParams()

    Object.entries(params || {}).forEach(([key, value]) => {
        if (value !== undefined) {
            normalizedParams.append(key, value === null ? 'null' : String(value))
        }
    })

    const stringifiedParams = normalizedParams.toString()

    return stringifiedParams.length > 0
        ? `/api/projects/${projectId}/session_recording_playlists/?${stringifiedParams}`
        : `/api/projects/${projectId}/session_recording_playlists/`
}

/**
 * Override list to include synthetic playlists.
 *
 * Synthetics have no DB row, so we compute each one's position in the merged
 * sort and split the requested page between synthetics and a DB queryset slice.
 * The merge/rank/sort is all in-memory, so each phase is wrapped in a span and
 * the input sizes are recorded as span attributes — a slow response on a team
 * with many playlists then shows up as a wide span against a large db_count.
 */
export const sessionRecordingPlaylistsList = async (
    projectId: string,
    params?: SessionRecordingPlaylistsListParams,
    options?: RequestInit
): Promise<PaginatedSessionRecordingPlaylistListApi> => {
    return apiMutator<PaginatedSessionRecordingPlaylistListApi>(
        getSessionRecordingPlaylistsListUrl(projectId, params),
        {
            ...options,
            method: 'GET',
        }
    )
}

export const getSessionRecordingPlaylistsCreateUrl = (projectId: string) => {
    return `/api/projects/${projectId}/session_recording_playlists/`
}

export const sessionRecordingPlaylistsCreate = async (
    projectId: string,
    sessionRecordingPlaylistApi?: NonReadonly<SessionRecordingPlaylistApi>,
    options?: RequestInit
): Promise<SessionRecordingPlaylistApi> => {
    return apiMutator<SessionRecordingPlaylistApi>(getSessionRecordingPlaylistsCreateUrl(projectId), {
        ...options,
        method: 'POST',
        headers: { 'Content-Type': 'application/json', ...options?.headers },
        body: JSON.stringify(sessionRecordingPlaylistApi),
    })
}

export const getSessionRecordingPlaylistsRetrieveUrl = (projectId: string, shortId: string) => {
    return `/api/projects/${projectId}/session_recording_playlists/${shortId}/`
}

export const sessionRecordingPlaylistsRetrieve = async (
    projectId: string,
    shortId: string,
    options?: RequestInit
): Promise<SessionRecordingPlaylistApi> => {
    return apiMutator<SessionRecordingPlaylistApi>(getSessionRecordingPlaylistsRetrieveUrl(projectId, shortId), {
        ...options,
        method: 'GET',
    })
}

export const getSessionRecordingPlaylistsUpdateUrl = (projectId: string, shortId: string) => {
    return `/api/projects/${projectId}/session_recording_playlists/${shortId}/`
}

export const sessionRecordingPlaylistsUpdate = async (
    projectId: string,
    shortId: string,
    sessionRecordingPlaylistApi?: NonReadonly<SessionRecordingPlaylistApi>,
    options?: RequestInit
): Promise<SessionRecordingPlaylistApi> => {
    return apiMutator<SessionRecordingPlaylistApi>(getSessionRecordingPlaylistsUpdateUrl(projectId, shortId), {
        ...options,
        method: 'PUT',
        headers: { 'Content-Type': 'application/json', ...options?.headers },
        body: JSON.stringify(sessionRecordingPlaylistApi),
    })
}

export const getSessionRecordingPlaylistsPartialUpdateUrl = (projectId: string, shortId: string) => {
    return `/api/projects/${projectId}/session_recording_playlists/${shortId}/`
}

export const sessionRecordingPlaylistsPartialUpdate = async (
    projectId: string,
    shortId: string,
    patchedSessionRecordingPlaylistApi?: NonReadonly<PatchedSessionRecordingPlaylistApi>,
    options?: RequestInit
): Promise<SessionRecordingPlaylistApi> => {
    return apiMutator<SessionRecordingPlaylistApi>(getSessionRecordingPlaylistsPartialUpdateUrl(projectId, shortId), {
        ...options,
        method: 'PATCH',
        headers: { 'Content-Type': 'application/json', ...options?.headers },
        body: JSON.stringify(patchedSessionRecordingPlaylistApi),
    })
}

export const getSessionRecordingPlaylistsDestroyUrl = (projectId: string, shortId: string) => {
    return `/api/projects/${projectId}/session_recording_playlists/${shortId}/`
}

/**
 * Hard delete of this model is not allowed. Use a patch API call to set "deleted" to true
 */
export const sessionRecordingPlaylistsDestroy = async (
    projectId: string,
    shortId: string,
    options?: RequestInit
): Promise<unknown> => {
    return apiMutator<unknown>(getSessionRecordingPlaylistsDestroyUrl(projectId, shortId), {
        ...options,
        method: 'DELETE',
    })
}

export const getSessionRecordingPlaylistsRecordingsRetrieveUrl = (projectId: string, shortId: string) => {
    return `/api/projects/${projectId}/session_recording_playlists/${shortId}/recordings/`
}

export const sessionRecordingPlaylistsRecordingsRetrieve = async (
    projectId: string,
    shortId: string,
    options?: RequestInit
): Promise<void> => {
    return apiMutator<void>(getSessionRecordingPlaylistsRecordingsRetrieveUrl(projectId, shortId), {
        ...options,
        method: 'GET',
    })
}

export const getSessionRecordingPlaylistsRecordingsCreateUrl = (
    projectId: string,
    shortId: string,
    sessionRecordingId: string
) => {
    return `/api/projects/${projectId}/session_recording_playlists/${shortId}/recordings/${sessionRecordingId}/`
}

export const sessionRecordingPlaylistsRecordingsCreate = async (
    projectId: string,
    shortId: string,
    sessionRecordingId: string,
    sessionRecordingPlaylistApi?: NonReadonly<SessionRecordingPlaylistApi>,
    options?: RequestInit
): Promise<void> => {
    return apiMutator<void>(getSessionRecordingPlaylistsRecordingsCreateUrl(projectId, shortId, sessionRecordingId), {
        ...options,
        method: 'POST',
        headers: { 'Content-Type': 'application/json', ...options?.headers },
        body: JSON.stringify(sessionRecordingPlaylistApi),
    })
}

export const getSessionRecordingPlaylistsRecordingsDestroyUrl = (
    projectId: string,
    shortId: string,
    sessionRecordingId: string
) => {
    return `/api/projects/${projectId}/session_recording_playlists/${shortId}/recordings/${sessionRecordingId}/`
}

export const sessionRecordingPlaylistsRecordingsDestroy = async (
    projectId: string,
    shortId: string,
    sessionRecordingId: string,
    options?: RequestInit
): Promise<void> => {
    return apiMutator<void>(getSessionRecordingPlaylistsRecordingsDestroyUrl(projectId, shortId, sessionRecordingId), {
        ...options,
        method: 'DELETE',
    })
}

export const getSessionRecordingsListUrl = (projectId: string, params?: SessionRecordingsListParams) => {
    const normalizedParams = new URLSearchParams()

    Object.entries(params || {}).forEach(([key, value]) => {
        if (value !== undefined) {
            normalizedParams.append(key, value === null ? 'null' : String(value))
        }
    })

    const stringifiedParams = normalizedParams.toString()

    return stringifiedParams.length > 0
        ? `/api/projects/${projectId}/session_recordings/?${stringifiedParams}`
        : `/api/projects/${projectId}/session_recordings/`
}

export const sessionRecordingsList = async (
    projectId: string,
    params?: SessionRecordingsListParams,
    options?: RequestInit
): Promise<SessionRecordingListResponseApi> => {
    return apiMutator<SessionRecordingListResponseApi>(getSessionRecordingsListUrl(projectId, params), {
        ...options,
        method: 'GET',
    })
}

export const getSessionRecordingsRetrieveUrl = (projectId: string, id: string) => {
    return `/api/projects/${projectId}/session_recordings/${id}/`
}

export const sessionRecordingsRetrieve = async (
    projectId: string,
    id: string,
    options?: RequestInit
): Promise<SessionRecordingApi> => {
    return apiMutator<SessionRecordingApi>(getSessionRecordingsRetrieveUrl(projectId, id), {
        ...options,
        method: 'GET',
    })
}

export const getSessionRecordingsUpdateUrl = (projectId: string, id: string) => {
    return `/api/projects/${projectId}/session_recordings/${id}/`
}

export const sessionRecordingsUpdate = async (
    projectId: string,
    id: string,
    sessionRecordingApi?: NonReadonly<SessionRecordingApi>,
    options?: RequestInit
): Promise<SessionRecordingApi> => {
    return apiMutator<SessionRecordingApi>(getSessionRecordingsUpdateUrl(projectId, id), {
        ...options,
        method: 'PUT',
        headers: { 'Content-Type': 'application/json', ...options?.headers },
        body: JSON.stringify(sessionRecordingApi),
    })
}

export const getSessionRecordingsPartialUpdateUrl = (projectId: string, id: string) => {
    return `/api/projects/${projectId}/session_recordings/${id}/`
}

export const sessionRecordingsPartialUpdate = async (
    projectId: string,
    id: string,
    patchedSessionRecordingApi?: NonReadonly<PatchedSessionRecordingApi>,
    options?: RequestInit
): Promise<SessionRecordingApi> => {
    return apiMutator<SessionRecordingApi>(getSessionRecordingsPartialUpdateUrl(projectId, id), {
        ...options,
        method: 'PATCH',
        headers: { 'Content-Type': 'application/json', ...options?.headers },
        body: JSON.stringify(patchedSessionRecordingApi),
    })
}

export const getSessionRecordingsDestroyUrl = (projectId: string, id: string) => {
    return `/api/projects/${projectId}/session_recordings/${id}/`
}

export const sessionRecordingsDestroy = async (projectId: string, id: string, options?: RequestInit): Promise<void> => {
    return apiMutator<void>(getSessionRecordingsDestroyUrl(projectId, id), {
        ...options,
        method: 'DELETE',
    })
}

export const getSessionRecordingsConsoleLogsRetrieveUrl = (
    projectId: string,
    id: string,
    params?: SessionRecordingsConsoleLogsRetrieveParams
) => {
    const normalizedParams = new URLSearchParams()

    Object.entries(params || {}).forEach(([key, value]) => {
        if (value !== undefined) {
            normalizedParams.append(key, value === null ? 'null' : String(value))
        }
    })

    const stringifiedParams = normalizedParams.toString()

    return stringifiedParams.length > 0
        ? `/api/projects/${projectId}/session_recordings/${id}/console_logs/?${stringifiedParams}`
        : `/api/projects/${projectId}/session_recordings/${id}/console_logs/`
}

/**
 * Returns the browser console messages captured during a recording, oldest first.
 * @summary List console logs of a session recording
 */
export const sessionRecordingsConsoleLogsRetrieve = async (
    projectId: string,
    id: string,
    params?: SessionRecordingsConsoleLogsRetrieveParams,
    options?: RequestInit
): Promise<SessionRecordingConsoleLogsResponseApi> => {
    return apiMutator<SessionRecordingConsoleLogsResponseApi>(
        getSessionRecordingsConsoleLogsRetrieveUrl(projectId, id, params),
        {
            ...options,
            method: 'GET',
        }
    )
}

export const getSessionRecordingsBulkDeleteCreateUrl = (projectId: string) => {
    return `/api/projects/${projectId}/session_recordings/bulk_delete/`
}

/**
 * Delete a batch of session recordings by session ID. Deletion is permanent and cannot be undone. IDs that don't match an existing recording are skipped and counted in `total_requested` but not `deleted_count`.
 */
export const sessionRecordingsBulkDeleteCreate = async (
    projectId: string,
    sessionRecordingBulkDeleteRequestApi: SessionRecordingBulkDeleteRequestApi,
    options?: RequestInit
): Promise<SessionRecordingBulkDeleteResponseApi> => {
    return apiMutator<SessionRecordingBulkDeleteResponseApi>(getSessionRecordingsBulkDeleteCreateUrl(projectId), {
        ...options,
        method: 'POST',
        headers: { 'Content-Type': 'application/json', ...options?.headers },
        body: JSON.stringify(sessionRecordingBulkDeleteRequestApi),
    })
}
