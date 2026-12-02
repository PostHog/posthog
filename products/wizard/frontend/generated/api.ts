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
    PaginatedWizardProgramListApi,
    PaginatedWizardRunArtifactListApi,
    PaginatedWizardRunListApi,
    PaginatedWizardSessionDTOListApi,
    PatchedWizardRunStatusUpdateRequestApi,
    RecordWizardScanRequestApi,
    UpdateWizardRunTaskListApi,
    UpsertWizardSessionRequestApi,
    WizardDetectedWarehouseSourceApi,
    WizardDiscoveryDetectedSourcesRetrieveParams,
    WizardInstallStartApi,
    WizardInstallStartRequestApi,
    WizardInstallStatusApi,
    WizardRegistryListParams,
    WizardRunApi,
    WizardRunCreateRequestApi,
    WizardRunProjectPickRequestApi,
    WizardRunTaskListApi,
    WizardRunsArtifactsListParams,
    WizardRunsListParams,
    WizardScanResultApi,
    WizardSessionDTOApi,
    WizardSessionsLatestRetrieveParams,
    WizardSessionsListParams,
    WizardSessionsStreamRetrieveParams,
    WizardToolCatalogApi,
} from './api.schemas'

export const getWizardDiscoveryCreateUrl = (projectId: string) => {
    return `/api/projects/${projectId}/wizard/discovery/`
}

/**
 * @summary Record the tools and projects a wizard scan found in a codebase
 */
export const wizardDiscoveryCreate = async (
    projectId: string,
    recordWizardScanRequestApi: RecordWizardScanRequestApi,
    options?: RequestInit
): Promise<WizardScanResultApi> => {
    return apiMutator<WizardScanResultApi>(getWizardDiscoveryCreateUrl(projectId), {
        ...options,
        method: 'POST',
        headers: { 'Content-Type': 'application/json', ...options?.headers },
        body: JSON.stringify(recordWizardScanRequestApi),
    })
}

export const getWizardDiscoveryDetectedSourcesRetrieveUrl = (
    projectId: string,
    params?: WizardDiscoveryDetectedSourcesRetrieveParams
) => {
    const normalizedParams = new URLSearchParams()

    Object.entries(params || {}).forEach(([key, value]) => {
        if (value !== undefined) {
            normalizedParams.append(key, value === null ? 'null' : String(value))
        }
    })

    const stringifiedParams = normalizedParams.toString()

    return stringifiedParams.length > 0
        ? `/api/projects/${projectId}/wizard/discovery/detected_sources/?${stringifiedParams}`
        : `/api/projects/${projectId}/wizard/discovery/detected_sources/`
}

/**
 * @summary List the data warehouse sources wizard scans found in this project's codebases
 */
export const wizardDiscoveryDetectedSourcesRetrieve = async (
    projectId: string,
    params?: WizardDiscoveryDetectedSourcesRetrieveParams,
    options?: RequestInit
): Promise<WizardDetectedWarehouseSourceApi[]> => {
    return apiMutator<WizardDetectedWarehouseSourceApi[]>(
        getWizardDiscoveryDetectedSourcesRetrieveUrl(projectId, params),
        {
            ...options,
            method: 'GET',
        }
    )
}

export const getWizardInstallsCreateUrl = (projectId: string) => {
    return `/api/projects/${projectId}/wizard/installs/`
}

/**
 * Start the setup agent in the cloud on a GitHub repository of this project. It adds PostHog to the code and opens a pull request. Each user can have one setup run active per project at a time.
 * @summary Start a setup run
 */
export const wizardInstallsCreate = async (
    projectId: string,
    wizardInstallStartRequestApi: WizardInstallStartRequestApi,
    options?: RequestInit
): Promise<WizardInstallStartApi> => {
    return apiMutator<WizardInstallStartApi>(getWizardInstallsCreateUrl(projectId), {
        ...options,
        method: 'POST',
        headers: { 'Content-Type': 'application/json', ...options?.headers },
        body: JSON.stringify(wizardInstallStartRequestApi),
    })
}

export const getWizardInstallsRetrieveUrl = (projectId: string, runId: string) => {
    return `/api/projects/${projectId}/wizard/installs/${runId}/`
}

/**
 * Get the status of a cloud setup run, its task list, the pull request link once it exists, and a next step to relay to the user.
 * @summary Get a setup run's status
 */
export const wizardInstallsRetrieve = async (
    projectId: string,
    runId: string,
    options?: RequestInit
): Promise<WizardInstallStatusApi> => {
    return apiMutator<WizardInstallStatusApi>(getWizardInstallsRetrieveUrl(projectId, runId), {
        ...options,
        method: 'GET',
    })
}

export const getWizardRegistryListUrl = (projectId: string, params?: WizardRegistryListParams) => {
    const normalizedParams = new URLSearchParams()

    Object.entries(params || {}).forEach(([key, value]) => {
        if (value !== undefined) {
            normalizedParams.append(key, value === null ? 'null' : String(value))
        }
    })

    const stringifiedParams = normalizedParams.toString()

    return stringifiedParams.length > 0
        ? `/api/projects/${projectId}/wizard/registry/?${stringifiedParams}`
        : `/api/projects/${projectId}/wizard/registry/`
}

/**
 * List Wizard programs available for this project.
 */
export const wizardRegistryList = async (
    projectId: string,
    params?: WizardRegistryListParams,
    options?: RequestInit
): Promise<PaginatedWizardProgramListApi> => {
    return apiMutator<PaginatedWizardProgramListApi>(getWizardRegistryListUrl(projectId, params), {
        ...options,
        method: 'GET',
    })
}

export const getWizardRunsListUrl = (projectId: string, params?: WizardRunsListParams) => {
    const normalizedParams = new URLSearchParams()

    Object.entries(params || {}).forEach(([key, value]) => {
        if (value !== undefined) {
            normalizedParams.append(key, value === null ? 'null' : String(value))
        }
    })

    const stringifiedParams = normalizedParams.toString()

    return stringifiedParams.length > 0
        ? `/api/projects/${projectId}/wizard/runs/?${stringifiedParams}`
        : `/api/projects/${projectId}/wizard/runs/`
}

/**
 * List Wizard runs for this project, ordered from newest to oldest.
 */
export const wizardRunsList = async (
    projectId: string,
    params?: WizardRunsListParams,
    options?: RequestInit
): Promise<PaginatedWizardRunListApi> => {
    return apiMutator<PaginatedWizardRunListApi>(getWizardRunsListUrl(projectId, params), {
        ...options,
        method: 'GET',
    })
}

export const getWizardRunsCreateUrl = (projectId: string) => {
    return `/api/projects/${projectId}/wizard/runs/`
}

/**
 * Create a local or cloud Wizard run for a project workspace.
 */
export const wizardRunsCreate = async (
    projectId: string,
    wizardRunCreateRequestApi: WizardRunCreateRequestApi,
    options?: RequestInit
): Promise<WizardRunApi> => {
    return apiMutator<WizardRunApi>(getWizardRunsCreateUrl(projectId), {
        ...options,
        method: 'POST',
        headers: { 'Content-Type': 'application/json', ...options?.headers },
        body: JSON.stringify(wizardRunCreateRequestApi),
    })
}

export const getWizardRunsRetrieveUrl = (projectId: string, runId: string) => {
    return `/api/projects/${projectId}/wizard/runs/${runId}/`
}

/**
 * Retrieve a Wizard run in this project.
 */
export const wizardRunsRetrieve = async (
    projectId: string,
    runId: string,
    options?: RequestInit
): Promise<WizardRunApi> => {
    return apiMutator<WizardRunApi>(getWizardRunsRetrieveUrl(projectId, runId), {
        ...options,
        method: 'GET',
    })
}

export const getWizardRunsPartialUpdateUrl = (projectId: string, runId: string) => {
    return `/api/projects/${projectId}/wizard/runs/${runId}/`
}

/**
 * Change the terminal status of a local Wizard run.
 */
export const wizardRunsPartialUpdate = async (
    projectId: string,
    runId: string,
    patchedWizardRunStatusUpdateRequestApi?: PatchedWizardRunStatusUpdateRequestApi,
    options?: RequestInit
): Promise<WizardRunApi> => {
    return apiMutator<WizardRunApi>(getWizardRunsPartialUpdateUrl(projectId, runId), {
        ...options,
        method: 'PATCH',
        headers: { 'Content-Type': 'application/json', ...options?.headers },
        body: JSON.stringify(patchedWizardRunStatusUpdateRequestApi),
    })
}

export const getWizardRunsArtifactsListUrl = (
    projectId: string,
    runId: string,
    params?: WizardRunsArtifactsListParams
) => {
    const normalizedParams = new URLSearchParams()

    Object.entries(params || {}).forEach(([key, value]) => {
        if (value !== undefined) {
            normalizedParams.append(key, value === null ? 'null' : String(value))
        }
    })

    const stringifiedParams = normalizedParams.toString()

    return stringifiedParams.length > 0
        ? `/api/projects/${projectId}/wizard/runs/${runId}/artifacts/?${stringifiedParams}`
        : `/api/projects/${projectId}/wizard/runs/${runId}/artifacts/`
}

/**
 * List metadata for artifacts produced by a Wizard run.
 */
export const wizardRunsArtifactsList = async (
    projectId: string,
    runId: string,
    params?: WizardRunsArtifactsListParams,
    options?: RequestInit
): Promise<PaginatedWizardRunArtifactListApi> => {
    return apiMutator<PaginatedWizardRunArtifactListApi>(getWizardRunsArtifactsListUrl(projectId, runId, params), {
        ...options,
        method: 'GET',
    })
}

export const getWizardRunsArtifactsContentRetrieveUrl = (projectId: string, runId: string, id: string) => {
    return `/api/projects/${projectId}/wizard/runs/${runId}/artifacts/${id}/content/`
}

/**
 * Get the unified git diff stored for a Wizard run artifact.
 */
export const wizardRunsArtifactsContentRetrieve = async (
    projectId: string,
    runId: string,
    id: string,
    options?: RequestInit
): Promise<string> => {
    return apiMutator<string>(getWizardRunsArtifactsContentRetrieveUrl(projectId, runId, id), {
        ...options,
        method: 'GET',
    })
}

export const getWizardRunsProjectSelectionCreateUrl = (projectId: string, runId: string) => {
    return `/api/projects/${projectId}/wizard/runs/${runId}/project_selection/`
}

/**
 * Pick the project a cloud Wizard run works in, while the run waits for that pick.
 */
export const wizardRunsProjectSelectionCreate = async (
    projectId: string,
    runId: string,
    wizardRunProjectPickRequestApi: WizardRunProjectPickRequestApi,
    options?: RequestInit
): Promise<WizardRunApi> => {
    return apiMutator<WizardRunApi>(getWizardRunsProjectSelectionCreateUrl(projectId, runId), {
        ...options,
        method: 'POST',
        headers: { 'Content-Type': 'application/json', ...options?.headers },
        body: JSON.stringify(wizardRunProjectPickRequestApi),
    })
}

export const getWizardRunsStreamRetrieveUrl = (projectId: string, runId: string) => {
    return `/api/projects/${projectId}/wizard/runs/${runId}/stream/`
}

/**
 * Stream the current run state and subsequent updates. Use EventSource to consume this endpoint.
 */
export const wizardRunsStreamRetrieve = async (
    projectId: string,
    runId: string,
    options?: RequestInit
): Promise<string | void> => {
    return apiMutator<string | void>(getWizardRunsStreamRetrieveUrl(projectId, runId), {
        ...options,
        method: 'GET',
    })
}

export const getWizardRunsTasksRetrieveUrl = (projectId: string, runId: string) => {
    return `/api/projects/${projectId}/wizard/runs/${runId}/tasks/`
}

/**
 * API endpoints for managing Wizard run tasks. Access is scoped to the Wizard only.
 *
 * The Wizard should be the only client that can update the tasks of a run.
 */
export const wizardRunsTasksRetrieve = async (
    projectId: string,
    runId: string,
    options?: RequestInit
): Promise<WizardRunTaskListApi> => {
    return apiMutator<WizardRunTaskListApi>(getWizardRunsTasksRetrieveUrl(projectId, runId), {
        ...options,
        method: 'GET',
    })
}

export const getWizardRunsTasksUpdateUrl = (projectId: string, runId: string) => {
    return `/api/projects/${projectId}/wizard/runs/${runId}/tasks/`
}

/**
 * API endpoints for managing Wizard run tasks. Access is scoped to the Wizard only.
 *
 * The Wizard should be the only client that can update the tasks of a run.
 */
export const wizardRunsTasksUpdate = async (
    projectId: string,
    runId: string,
    updateWizardRunTaskListApi: UpdateWizardRunTaskListApi,
    options?: RequestInit
): Promise<void> => {
    return apiMutator<void>(getWizardRunsTasksUpdateUrl(projectId, runId), {
        ...options,
        method: 'PUT',
        headers: { 'Content-Type': 'application/json', ...options?.headers },
        body: JSON.stringify(updateWizardRunTaskListApi),
    })
}

export const getWizardSessionsListUrl = (projectId: string, params?: WizardSessionsListParams) => {
    const normalizedParams = new URLSearchParams()

    Object.entries(params || {}).forEach(([key, value]) => {
        if (value !== undefined) {
            normalizedParams.append(key, value === null ? 'null' : String(value))
        }
    })

    const stringifiedParams = normalizedParams.toString()

    return stringifiedParams.length > 0
        ? `/api/projects/${projectId}/wizard/sessions/?${stringifiedParams}`
        : `/api/projects/${projectId}/wizard/sessions/`
}

/**
 * List wizard sessions for the project, ordered by started_at desc. This should only be called by the PostHog Wizard. Optional filters: ?workflow_id=<id> and ?skill_id=<id>.
 */
export const wizardSessionsList = async (
    projectId: string,
    params?: WizardSessionsListParams,
    options?: RequestInit
): Promise<PaginatedWizardSessionDTOListApi> => {
    return apiMutator<PaginatedWizardSessionDTOListApi>(getWizardSessionsListUrl(projectId, params), {
        ...options,
        method: 'GET',
    })
}

export const getWizardSessionsCreateUrl = (projectId: string) => {
    return `/api/projects/${projectId}/wizard/sessions/`
}

/**
 * Upsert a wizard session. The `session_id` key is the idempotency anchor — reposting the same `session_id` replaces the existing row. Returns 201 on create, 200 on update.
 */
export const wizardSessionsCreate = async (
    projectId: string,
    upsertWizardSessionRequestApi: UpsertWizardSessionRequestApi,
    options?: RequestInit
): Promise<WizardSessionDTOApi> => {
    return apiMutator<WizardSessionDTOApi>(getWizardSessionsCreateUrl(projectId), {
        ...options,
        method: 'POST',
        headers: { 'Content-Type': 'application/json', ...options?.headers },
        body: JSON.stringify(upsertWizardSessionRequestApi),
    })
}

export const getWizardSessionsRetrieveUrl = (projectId: string, sessionId: string) => {
    return `/api/projects/${projectId}/wizard/sessions/${sessionId}/`
}

/**
 * Retrieve a single wizard session by its session_id.
 */
export const wizardSessionsRetrieve = async (
    projectId: string,
    sessionId: string,
    options?: RequestInit
): Promise<WizardSessionDTOApi> => {
    return apiMutator<WizardSessionDTOApi>(getWizardSessionsRetrieveUrl(projectId, sessionId), {
        ...options,
        method: 'GET',
    })
}

export const getWizardSessionsLatestRetrieveUrl = (projectId: string, params: WizardSessionsLatestRetrieveParams) => {
    const normalizedParams = new URLSearchParams()

    Object.entries(params || {}).forEach(([key, value]) => {
        if (value !== undefined) {
            normalizedParams.append(key, value === null ? 'null' : String(value))
        }
    })

    const stringifiedParams = normalizedParams.toString()

    return stringifiedParams.length > 0
        ? `/api/projects/${projectId}/wizard/sessions/latest/?${stringifiedParams}`
        : `/api/projects/${projectId}/wizard/sessions/latest/`
}

/**
 * Return the single most-recent wizard session for a workflow (and optional skill), or 204 if none exists. Unlike `list`, this is a point lookup the app shell uses to decide whether to open the live SSE stream — it never returns a collection, and 'no run' is a 204 rather than a 404 so clients don't conflate it with a missing endpoint.
 */
export const wizardSessionsLatestRetrieve = async (
    projectId: string,
    params: WizardSessionsLatestRetrieveParams,
    options?: RequestInit
): Promise<WizardSessionDTOApi | void> => {
    return apiMutator<WizardSessionDTOApi | void>(getWizardSessionsLatestRetrieveUrl(projectId, params), {
        ...options,
        method: 'GET',
    })
}

export const getWizardSessionsStreamRetrieveUrl = (projectId: string, params: WizardSessionsStreamRetrieveParams) => {
    const normalizedParams = new URLSearchParams()

    Object.entries(params || {}).forEach(([key, value]) => {
        if (value !== undefined) {
            normalizedParams.append(key, value === null ? 'null' : String(value))
        }
    })

    const stringifiedParams = normalizedParams.toString()

    return stringifiedParams.length > 0
        ? `/api/projects/${projectId}/wizard/sessions/stream/?${stringifiedParams}`
        : `/api/projects/${projectId}/wizard/sessions/stream/`
}

/**
 * Server-Sent Events stream of wizard session updates for a (workflow_id, skill_id) pair. On connect, the current latest session (if any) is emitted as the first event; subsequent upserts are streamed in real time. The server closes the connection after 900 seconds with an `event: end` line so the client (EventSource) can reconnect.
 *
 * **SDK consumers**: do not call the generated fetch wrapper for this path — it will buffer the entire infinite stream. Use the URL builder (`getWizardSessionsStreamRetrieveUrl`) with the browser's `EventSource` API instead.
 */
export const wizardSessionsStreamRetrieve = async (
    projectId: string,
    params: WizardSessionsStreamRetrieveParams,
    options?: RequestInit
): Promise<string> => {
    return apiMutator<string>(getWizardSessionsStreamRetrieveUrl(projectId, params), {
        ...options,
        method: 'GET',
    })
}

export const getWizardToolCatalogListUrl = () => {
    return `/api/wizard/tool_catalog/`
}

/**
 * Every tool the wizard can detect in a codebase, with the signals that identify it.
 * @summary Get the wizard tool catalog
 */
export const wizardToolCatalogList = async (options?: RequestInit): Promise<WizardToolCatalogApi> => {
    return apiMutator<WizardToolCatalogApi>(getWizardToolCatalogListUrl(), {
        ...options,
        method: 'GET',
    })
}
