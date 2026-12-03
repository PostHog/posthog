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
    ChannelWikiPageApi,
    CommitBundleApi,
    ContextLayerAgentDreamPagesRetrieveParams,
    ContextLayerAgentDreamTreeRetrieveParams,
    ContextLayerAgentPagesRetrieveParams,
    ContextLayerPagesRetrieveParams,
    ContextLayerProposalsListParams,
    ContextLayerStatusApi,
    DreamPageDeleteApi,
    DreamPageWriteApi,
    DreamPublishApi,
    DreamRunDetailApi,
    DreamRunListApi,
    PaginatedWikiPageProposalListApi,
    WikiExportApi,
    WikiHealthReportApi,
    WikiPageApi,
    WikiPageProposalApi,
    WikiPageProposalWriteApi,
    WikiPageWriteApi,
    WikiTreeApi,
} from './api.schemas'

export const getContextLayerChannelPagesRetrieveUrl = (organizationId: string, channelId: string) => {
    return `/api/organizations/${organizationId}/context_layer/channel-pages/${channelId}/`
}

/**
 * The organization's context wiki: a git repo of Markdown pages hosted by PostHog.
 * @summary Resolve a channel's wiki page
 */
export const contextLayerChannelPagesRetrieve = async (
    organizationId: string,
    channelId: string,
    options?: RequestInit
): Promise<ChannelWikiPageApi> => {
    return apiMutator<ChannelWikiPageApi>(getContextLayerChannelPagesRetrieveUrl(organizationId, channelId), {
        ...options,
        method: 'GET',
    })
}

export const getContextLayerCommitsCreateUrl = (organizationId: string) => {
    return `/api/organizations/${organizationId}/context_layer/commits/`
}

/**
 * The organization's context wiki: a git repo of Markdown pages hosted by PostHog.
 * @summary Land agent commits from a git bundle
 */
export const contextLayerCommitsCreate = async (
    organizationId: string,
    commitBundleApi: CommitBundleApi,
    options?: RequestInit
): Promise<ContextLayerStatusApi> => {
    const formData = new FormData()
    formData.append(`bundle`, commitBundleApi.bundle)
    if (commitBundleApi.summary !== undefined) {
        formData.append(`summary`, commitBundleApi.summary)
    }
    if (commitBundleApi.branch !== undefined && commitBundleApi.branch !== null) {
        formData.append(`branch`, commitBundleApi.branch)
    }

    return apiMutator<ContextLayerStatusApi>(getContextLayerCommitsCreateUrl(organizationId), {
        ...options,
        method: 'POST',
        body: formData,
    })
}

export const getContextLayerDreamsListUrl = (organizationId: string) => {
    return `/api/organizations/${organizationId}/context_layer/dreams/`
}

/**
 * The active dreaming task, when present, plus every landed run newest first. A landed run is one merge commit `dream: <date>` whose body is the summary; its changes are on the detail read.
 * @summary List dream runs
 */
export const contextLayerDreamsList = async (
    organizationId: string,
    options?: RequestInit
): Promise<DreamRunListApi> => {
    return apiMutator<DreamRunListApi>(getContextLayerDreamsListUrl(organizationId), {
        ...options,
        method: 'GET',
    })
}

export const getContextLayerDreamsRetrieveUrl = (organizationId: string, sha: string) => {
    return `/api/organizations/${organizationId}/context_layer/dreams/${sha}/`
}

/**
 * One dreaming run with the per-file unified patches it landed.
 * @summary Read one dream run
 */
export const contextLayerDreamsRetrieve = async (
    organizationId: string,
    sha: string,
    options?: RequestInit
): Promise<DreamRunDetailApi> => {
    return apiMutator<DreamRunDetailApi>(getContextLayerDreamsRetrieveUrl(organizationId, sha), {
        ...options,
        method: 'GET',
    })
}

export const getContextLayerEnableCreateUrl = (organizationId: string) => {
    return `/api/organizations/${organizationId}/context_layer/enable/`
}

/**
 * Create the organization's wiki with the default structure and import existing channel CONTEXT.md documents once. Idempotent.
 * @summary Enable the context layer
 */
export const contextLayerEnableCreate = async (
    organizationId: string,
    options?: RequestInit
): Promise<ContextLayerStatusApi> => {
    return apiMutator<ContextLayerStatusApi>(getContextLayerEnableCreateUrl(organizationId), {
        ...options,
        method: 'POST',
    })
}

export const getContextLayerExportRetrieveUrl = (organizationId: string) => {
    return `/api/organizations/${organizationId}/context_layer/export/`
}

/**
 * A short-lived download URL for the wiki's current bundle: the whole repo and its history, one file, standard git.
 * @summary Export the wiki
 */
export const contextLayerExportRetrieve = async (
    organizationId: string,
    options?: RequestInit
): Promise<WikiExportApi> => {
    return apiMutator<WikiExportApi>(getContextLayerExportRetrieveUrl(organizationId), {
        ...options,
        method: 'GET',
    })
}

export const getContextLayerPagesRetrieveUrl = (organizationId: string, params: ContextLayerPagesRetrieveParams) => {
    const normalizedParams = new URLSearchParams()

    Object.entries(params || {}).forEach(([key, value]) => {
        if (value !== undefined) {
            normalizedParams.append(key, value === null ? 'null' : String(value))
        }
    })

    const stringifiedParams = normalizedParams.toString()

    return stringifiedParams.length > 0
        ? `/api/organizations/${organizationId}/context_layer/pages/?${stringifiedParams}`
        : `/api/organizations/${organizationId}/context_layer/pages/`
}

/**
 * The organization's context wiki: a git repo of Markdown pages hosted by PostHog.
 * @summary Read a wiki page
 */
export const contextLayerPagesRetrieve = async (
    organizationId: string,
    params: ContextLayerPagesRetrieveParams,
    options?: RequestInit
): Promise<WikiPageApi> => {
    return apiMutator<WikiPageApi>(getContextLayerPagesRetrieveUrl(organizationId, params), {
        ...options,
        method: 'GET',
    })
}

export const getContextLayerPagesUpdateUrl = (organizationId: string) => {
    return `/api/organizations/${organizationId}/context_layer/pages/`
}

/**
 * The organization's context wiki: a git repo of Markdown pages hosted by PostHog.
 * @summary Create or replace a wiki page
 */
export const contextLayerPagesUpdate = async (
    organizationId: string,
    wikiPageWriteApi: WikiPageWriteApi,
    options?: RequestInit
): Promise<ContextLayerStatusApi> => {
    return apiMutator<ContextLayerStatusApi>(getContextLayerPagesUpdateUrl(organizationId), {
        ...options,
        method: 'PUT',
        headers: { 'Content-Type': 'application/json', ...options?.headers },
        body: JSON.stringify(wikiPageWriteApi),
    })
}

export const getContextLayerProposalsListUrl = (organizationId: string, params?: ContextLayerProposalsListParams) => {
    const normalizedParams = new URLSearchParams()

    Object.entries(params || {}).forEach(([key, value]) => {
        if (value !== undefined) {
            normalizedParams.append(key, value === null ? 'null' : String(value))
        }
    })

    const stringifiedParams = normalizedParams.toString()

    return stringifiedParams.length > 0
        ? `/api/organizations/${organizationId}/context_layer/proposals/?${stringifiedParams}`
        : `/api/organizations/${organizationId}/context_layer/proposals/`
}

/**
 * The organization's context wiki: a git repo of Markdown pages hosted by PostHog.
 * @summary List your pending wiki edits
 */
export const contextLayerProposalsList = async (
    organizationId: string,
    params?: ContextLayerProposalsListParams,
    options?: RequestInit
): Promise<PaginatedWikiPageProposalListApi> => {
    return apiMutator<PaginatedWikiPageProposalListApi>(getContextLayerProposalsListUrl(organizationId, params), {
        ...options,
        method: 'GET',
    })
}

export const getContextLayerProposalsApplyCreateUrl = (organizationId: string, proposalId: string) => {
    return `/api/organizations/${organizationId}/context_layer/proposals/${proposalId}/apply/`
}

/**
 * The organization's context wiki: a git repo of Markdown pages hosted by PostHog.
 * @summary Apply a reviewed wiki edit
 */
export const contextLayerProposalsApplyCreate = async (
    organizationId: string,
    proposalId: string,
    options?: RequestInit
): Promise<ContextLayerStatusApi> => {
    return apiMutator<ContextLayerStatusApi>(getContextLayerProposalsApplyCreateUrl(organizationId, proposalId), {
        ...options,
        method: 'POST',
    })
}

export const getContextLayerStatusRetrieveUrl = (organizationId: string) => {
    return `/api/organizations/${organizationId}/context_layer/status/`
}

/**
 * The organization's context wiki: a git repo of Markdown pages hosted by PostHog.
 * @summary Get the wiki head
 */
export const contextLayerStatusRetrieve = async (
    organizationId: string,
    options?: RequestInit
): Promise<ContextLayerStatusApi> => {
    return apiMutator<ContextLayerStatusApi>(getContextLayerStatusRetrieveUrl(organizationId), {
        ...options,
        method: 'GET',
    })
}

export const getContextLayerTreeRetrieveUrl = (organizationId: string) => {
    return `/api/organizations/${organizationId}/context_layer/tree/`
}

/**
 * The organization's context wiki: a git repo of Markdown pages hosted by PostHog.
 * @summary List wiki pages
 */
export const contextLayerTreeRetrieve = async (organizationId: string, options?: RequestInit): Promise<WikiTreeApi> => {
    return apiMutator<WikiTreeApi>(getContextLayerTreeRetrieveUrl(organizationId), {
        ...options,
        method: 'GET',
    })
}

export const getContextLayerWikiReportRetrieveUrl = (organizationId: string) => {
    return `/api/organizations/${organizationId}/context_layer/wiki/report/`
}

/**
 * The organization's context wiki: a git repo of Markdown pages hosted by PostHog.
 * @summary Report wiki health findings
 */
export const contextLayerWikiReportRetrieve = async (
    organizationId: string,
    options?: RequestInit
): Promise<WikiHealthReportApi> => {
    return apiMutator<WikiHealthReportApi>(getContextLayerWikiReportRetrieveUrl(organizationId), {
        ...options,
        method: 'GET',
    })
}

export const getContextLayerAgentChannelPagesRetrieveUrl = (projectId: string, channelId: string) => {
    return `/api/projects/${projectId}/context_layer/agent/channel-pages/${channelId}/`
}

/**
 * The channel's page path. When the channel has no page yet, responds with the canonical path to create it at and `exists: false`.
 * @summary Resolve a channel's wiki page
 */
export const contextLayerAgentChannelPagesRetrieve = async (
    projectId: string,
    channelId: string,
    options?: RequestInit
): Promise<ChannelWikiPageApi> => {
    return apiMutator<ChannelWikiPageApi>(getContextLayerAgentChannelPagesRetrieveUrl(projectId, channelId), {
        ...options,
        method: 'GET',
    })
}

export const getContextLayerAgentCommitsCreateUrl = (projectId: string) => {
    return `/api/projects/${projectId}/context_layer/agent/commits/`
}

/**
 * The same organization wiki, reached by an agent run inside a sandbox.
 *
 * This exists as a second, project-nested route because a sandbox run token
 * carries `scoped_teams`, and `APIScopePermission` accepts those only on a
 * project-nested view — on the organization-scoped route above, every sandbox
 * token is refused before it reaches any of this. The wiki is still one repo
 * per organization; the project in the path is how a run token proves which
 * organization it may act for, and is not a scope on the wiki itself.
 * @summary Land agent commits from a git bundle
 */
export const contextLayerAgentCommitsCreate = async (
    projectId: string,
    commitBundleApi: CommitBundleApi,
    options?: RequestInit
): Promise<ContextLayerStatusApi> => {
    const formData = new FormData()
    formData.append(`bundle`, commitBundleApi.bundle)
    if (commitBundleApi.summary !== undefined) {
        formData.append(`summary`, commitBundleApi.summary)
    }
    if (commitBundleApi.branch !== undefined && commitBundleApi.branch !== null) {
        formData.append(`branch`, commitBundleApi.branch)
    }

    return apiMutator<ContextLayerStatusApi>(getContextLayerAgentCommitsCreateUrl(projectId), {
        ...options,
        method: 'POST',
        body: formData,
    })
}

export const getContextLayerAgentDreamDeletionsCreateUrl = (projectId: string) => {
    return `/api/projects/${projectId}/context_layer/agent/dream/deletions/`
}

/**
 * The same organization wiki, reached by an agent run inside a sandbox.
 *
 * This exists as a second, project-nested route because a sandbox run token
 * carries `scoped_teams`, and `APIScopePermission` accepts those only on a
 * project-nested view — on the organization-scoped route above, every sandbox
 * token is refused before it reaches any of this. The wiki is still one repo
 * per organization; the project in the path is how a run token proves which
 * organization it may act for, and is not a scope on the wiki itself.
 * @summary Stage a page deletion in this dream's draft
 */
export const contextLayerAgentDreamDeletionsCreate = async (
    projectId: string,
    dreamPageDeleteApi: DreamPageDeleteApi,
    options?: RequestInit
): Promise<void> => {
    return apiMutator<void>(getContextLayerAgentDreamDeletionsCreateUrl(projectId), {
        ...options,
        method: 'POST',
        headers: { 'Content-Type': 'application/json', ...options?.headers },
        body: JSON.stringify(dreamPageDeleteApi),
    })
}

export const getContextLayerAgentDreamPagesRetrieveUrl = (
    projectId: string,
    params: ContextLayerAgentDreamPagesRetrieveParams
) => {
    const normalizedParams = new URLSearchParams()

    Object.entries(params || {}).forEach(([key, value]) => {
        if (value !== undefined) {
            normalizedParams.append(key, value === null ? 'null' : String(value))
        }
    })

    const stringifiedParams = normalizedParams.toString()

    return stringifiedParams.length > 0
        ? `/api/projects/${projectId}/context_layer/agent/dream/pages/?${stringifiedParams}`
        : `/api/projects/${projectId}/context_layer/agent/dream/pages/`
}

/**
 * The same organization wiki, reached by an agent run inside a sandbox.
 *
 * This exists as a second, project-nested route because a sandbox run token
 * carries `scoped_teams`, and `APIScopePermission` accepts those only on a
 * project-nested view — on the organization-scoped route above, every sandbox
 * token is refused before it reaches any of this. The wiki is still one repo
 * per organization; the project in the path is how a run token proves which
 * organization it may act for, and is not a scope on the wiki itself.
 * @summary Read a wiki page
 */
export const contextLayerAgentDreamPagesRetrieve = async (
    projectId: string,
    params: ContextLayerAgentDreamPagesRetrieveParams,
    options?: RequestInit
): Promise<WikiPageApi> => {
    return apiMutator<WikiPageApi>(getContextLayerAgentDreamPagesRetrieveUrl(projectId, params), {
        ...options,
        method: 'GET',
    })
}

export const getContextLayerAgentDreamPagesUpdateUrl = (projectId: string) => {
    return `/api/projects/${projectId}/context_layer/agent/dream/pages/`
}

/**
 * The same organization wiki, reached by an agent run inside a sandbox.
 *
 * This exists as a second, project-nested route because a sandbox run token
 * carries `scoped_teams`, and `APIScopePermission` accepts those only on a
 * project-nested view — on the organization-scoped route above, every sandbox
 * token is refused before it reaches any of this. The wiki is still one repo
 * per organization; the project in the path is how a run token proves which
 * organization it may act for, and is not a scope on the wiki itself.
 * @summary Stage a page in this dream's draft
 */
export const contextLayerAgentDreamPagesUpdate = async (
    projectId: string,
    dreamPageWriteApi: DreamPageWriteApi,
    options?: RequestInit
): Promise<void> => {
    return apiMutator<void>(getContextLayerAgentDreamPagesUpdateUrl(projectId), {
        ...options,
        method: 'PUT',
        headers: { 'Content-Type': 'application/json', ...options?.headers },
        body: JSON.stringify(dreamPageWriteApi),
    })
}

export const getContextLayerAgentDreamPublishCreateUrl = (projectId: string) => {
    return `/api/projects/${projectId}/context_layer/agent/dream/publish/`
}

/**
 * Land every staged page as tonight's dream merge commit. Nothing lands when any check fails.
 * @summary Publish this dream's draft
 */
export const contextLayerAgentDreamPublishCreate = async (
    projectId: string,
    dreamPublishApi: DreamPublishApi,
    options?: RequestInit
): Promise<ContextLayerStatusApi> => {
    return apiMutator<ContextLayerStatusApi>(getContextLayerAgentDreamPublishCreateUrl(projectId), {
        ...options,
        method: 'POST',
        headers: { 'Content-Type': 'application/json', ...options?.headers },
        body: JSON.stringify(dreamPublishApi),
    })
}

export const getContextLayerAgentDreamReportRetrieveUrl = (projectId: string) => {
    return `/api/projects/${projectId}/context_layer/agent/dream/report/`
}

/**
 * Structure errors (category `lint`), which block publishing, and health findings for the current head with this dream's draft applied.
 * @summary Check the wiki with this dream's draft
 */
export const contextLayerAgentDreamReportRetrieve = async (
    projectId: string,
    options?: RequestInit
): Promise<WikiHealthReportApi> => {
    return apiMutator<WikiHealthReportApi>(getContextLayerAgentDreamReportRetrieveUrl(projectId), {
        ...options,
        method: 'GET',
    })
}

export const getContextLayerAgentDreamTreeRetrieveUrl = (
    projectId: string,
    params?: ContextLayerAgentDreamTreeRetrieveParams
) => {
    const normalizedParams = new URLSearchParams()

    Object.entries(params || {}).forEach(([key, value]) => {
        if (value !== undefined) {
            normalizedParams.append(key, value === null ? 'null' : String(value))
        }
    })

    const stringifiedParams = normalizedParams.toString()

    return stringifiedParams.length > 0
        ? `/api/projects/${projectId}/context_layer/agent/dream/tree/?${stringifiedParams}`
        : `/api/projects/${projectId}/context_layer/agent/dream/tree/`
}

/**
 * Every page path at the current head, with pages this dream staged added and staged deletions removed.
 * @summary List wiki pages with this dream's draft
 */
export const contextLayerAgentDreamTreeRetrieve = async (
    projectId: string,
    params?: ContextLayerAgentDreamTreeRetrieveParams,
    options?: RequestInit
): Promise<WikiTreeApi> => {
    return apiMutator<WikiTreeApi>(getContextLayerAgentDreamTreeRetrieveUrl(projectId, params), {
        ...options,
        method: 'GET',
    })
}

export const getContextLayerAgentPagesRetrieveUrl = (
    projectId: string,
    params: ContextLayerAgentPagesRetrieveParams
) => {
    const normalizedParams = new URLSearchParams()

    Object.entries(params || {}).forEach(([key, value]) => {
        if (value !== undefined) {
            normalizedParams.append(key, value === null ? 'null' : String(value))
        }
    })

    const stringifiedParams = normalizedParams.toString()

    return stringifiedParams.length > 0
        ? `/api/projects/${projectId}/context_layer/agent/pages/?${stringifiedParams}`
        : `/api/projects/${projectId}/context_layer/agent/pages/`
}

/**
 * The same organization wiki, reached by an agent run inside a sandbox.
 *
 * This exists as a second, project-nested route because a sandbox run token
 * carries `scoped_teams`, and `APIScopePermission` accepts those only on a
 * project-nested view — on the organization-scoped route above, every sandbox
 * token is refused before it reaches any of this. The wiki is still one repo
 * per organization; the project in the path is how a run token proves which
 * organization it may act for, and is not a scope on the wiki itself.
 * @summary Read a wiki page
 */
export const contextLayerAgentPagesRetrieve = async (
    projectId: string,
    params: ContextLayerAgentPagesRetrieveParams,
    options?: RequestInit
): Promise<WikiPageApi> => {
    return apiMutator<WikiPageApi>(getContextLayerAgentPagesRetrieveUrl(projectId, params), {
        ...options,
        method: 'GET',
    })
}

export const getContextLayerAgentPagesUpdateUrl = (projectId: string) => {
    return `/api/projects/${projectId}/context_layer/agent/pages/`
}

/**
 * The same organization wiki, reached by an agent run inside a sandbox.
 *
 * This exists as a second, project-nested route because a sandbox run token
 * carries `scoped_teams`, and `APIScopePermission` accepts those only on a
 * project-nested view — on the organization-scoped route above, every sandbox
 * token is refused before it reaches any of this. The wiki is still one repo
 * per organization; the project in the path is how a run token proves which
 * organization it may act for, and is not a scope on the wiki itself.
 * @summary Create or replace a wiki page
 */
export const contextLayerAgentPagesUpdate = async (
    projectId: string,
    wikiPageWriteApi: WikiPageWriteApi,
    options?: RequestInit
): Promise<ContextLayerStatusApi> => {
    return apiMutator<ContextLayerStatusApi>(getContextLayerAgentPagesUpdateUrl(projectId), {
        ...options,
        method: 'PUT',
        headers: { 'Content-Type': 'application/json', ...options?.headers },
        body: JSON.stringify(wikiPageWriteApi),
    })
}

export const getContextLayerAgentProposalsCreateUrl = (projectId: string) => {
    return `/api/projects/${projectId}/context_layer/agent/proposals/`
}

/**
 * The same organization wiki, reached by an agent run inside a sandbox.
 *
 * This exists as a second, project-nested route because a sandbox run token
 * carries `scoped_teams`, and `APIScopePermission` accepts those only on a
 * project-nested view — on the organization-scoped route above, every sandbox
 * token is refused before it reaches any of this. The wiki is still one repo
 * per organization; the project in the path is how a run token proves which
 * organization it may act for, and is not a scope on the wiki itself.
 * @summary Propose a shared wiki edit for human review
 */
export const contextLayerAgentProposalsCreate = async (
    projectId: string,
    wikiPageProposalWriteApi: WikiPageProposalWriteApi,
    options?: RequestInit
): Promise<WikiPageProposalApi> => {
    return apiMutator<WikiPageProposalApi>(getContextLayerAgentProposalsCreateUrl(projectId), {
        ...options,
        method: 'POST',
        headers: { 'Content-Type': 'application/json', ...options?.headers },
        body: JSON.stringify(wikiPageProposalWriteApi),
    })
}
