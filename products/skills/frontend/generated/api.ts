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
    CommunitySkillApi,
    CommunitySkillInstallApi,
    CommunitySkillPublishResultApi,
    CommunitySkillRenderApi,
    CommunitySkillRenderResponseApi,
    CommunitySkillVoteResponseApi,
    CommunitySkillsListParams,
    LLMSkillApi,
    LLMSkillCreateApi,
    LLMSkillDuplicateApi,
    LLMSkillFileApi,
    LLMSkillFileCreateApi,
    LLMSkillFileRenameApi,
    LLMSkillImportApi,
    LLMSkillManifestApi,
    LLMSkillMarkdownApi,
    LLMSkillMarketplaceCommandApi,
    LLMSkillMarketplaceIssueApi,
    LLMSkillNamedLookupRequestApi,
    LLMSkillNamedLookupResponseApi,
    LLMSkillPublishToCommunityApi,
    LLMSkillRenameApi,
    LLMSkillResolveResponseApi,
    LLMSkillSearchResponseApi,
    LlmSkillsBundleRetrieveParams,
    LlmSkillsListParams,
    LlmSkillsManifestsListParams,
    LlmSkillsNameExportRetrieveParams,
    LlmSkillsNameFilesDestroyParams,
    LlmSkillsNameFilesRetrieveParams,
    LlmSkillsNameManifestRetrieveParams,
    LlmSkillsNameRetrieveParams,
    LlmSkillsNameSkillMdRetrieveParams,
    LlmSkillsResolveNameRetrieveParams,
    LlmSkillsSearchRetrieveParams,
    PaginatedCommunitySkillListListApi,
    PaginatedLLMSkillListListApi,
    PaginatedLLMSkillManifestListApi,
    PatchedLLMSkillPublishApi,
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

export const getCommunitySkillsListUrl = (projectId: string, params?: CommunitySkillsListParams) => {
    const normalizedParams = new URLSearchParams()

    Object.entries(params || {}).forEach(([key, value]) => {
        if (value !== undefined) {
            normalizedParams.append(key, value === null ? 'null' : String(value))
        }
    })

    const stringifiedParams = normalizedParams.toString()

    return stringifiedParams.length > 0
        ? `/api/projects/${projectId}/community_skills/?${stringifiedParams}`
        : `/api/projects/${projectId}/community_skills/`
}

export const communitySkillsList = async (
    projectId: string,
    params?: CommunitySkillsListParams,
    options?: RequestInit
): Promise<PaginatedCommunitySkillListListApi> => {
    return apiMutator<PaginatedCommunitySkillListListApi>(getCommunitySkillsListUrl(projectId, params), {
        ...options,
        method: 'GET',
    })
}

export const getCommunitySkillsRetrieveUrl = (projectId: string, slug: string) => {
    return `/api/projects/${projectId}/community_skills/${slug}/`
}

export const communitySkillsRetrieve = async (
    projectId: string,
    slug: string,
    options?: RequestInit
): Promise<CommunitySkillApi> => {
    return apiMutator<CommunitySkillApi>(getCommunitySkillsRetrieveUrl(projectId, slug), {
        ...options,
        method: 'GET',
    })
}

export const getCommunitySkillsInstallCreateUrl = (projectId: string, slug: string) => {
    return `/api/projects/${projectId}/community_skills/${slug}/install/`
}

export const communitySkillsInstallCreate = async (
    projectId: string,
    slug: string,
    communitySkillInstallApi?: CommunitySkillInstallApi,
    options?: RequestInit
): Promise<LLMSkillApi> => {
    return apiMutator<LLMSkillApi>(getCommunitySkillsInstallCreateUrl(projectId, slug), {
        ...options,
        method: 'POST',
        headers: { 'Content-Type': 'application/json', ...options?.headers },
        body: JSON.stringify(communitySkillInstallApi),
    })
}

export const getCommunitySkillsRenderCreateUrl = (projectId: string, slug: string) => {
    return `/api/projects/${projectId}/community_skills/${slug}/render/`
}

/**
 * Bind a catalog entry's template variables and return the text a create form starts from.
 *
 * Persists nothing, so it needs no more access than reading the catalog already does — the
 * result is prefill, and the caller creates the skill or scout through its own product's path.
 */
export const communitySkillsRenderCreate = async (
    projectId: string,
    slug: string,
    communitySkillRenderApi?: CommunitySkillRenderApi,
    options?: RequestInit
): Promise<CommunitySkillRenderResponseApi> => {
    return apiMutator<CommunitySkillRenderResponseApi>(getCommunitySkillsRenderCreateUrl(projectId, slug), {
        ...options,
        method: 'POST',
        headers: { 'Content-Type': 'application/json', ...options?.headers },
        body: JSON.stringify(communitySkillRenderApi),
    })
}

export const getCommunitySkillsVoteCreateUrl = (projectId: string, slug: string) => {
    return `/api/projects/${projectId}/community_skills/${slug}/vote/`
}

export const communitySkillsVoteCreate = async (
    projectId: string,
    slug: string,
    options?: RequestInit
): Promise<CommunitySkillVoteResponseApi> => {
    return apiMutator<CommunitySkillVoteResponseApi>(getCommunitySkillsVoteCreateUrl(projectId, slug), {
        ...options,
        method: 'POST',
    })
}

export const getLlmSkillsListUrl = (projectId: string, params?: LlmSkillsListParams) => {
    const normalizedParams = new URLSearchParams()

    Object.entries(params || {}).forEach(([key, value]) => {
        if (value !== undefined) {
            normalizedParams.append(key, value === null ? 'null' : String(value))
        }
    })

    const stringifiedParams = normalizedParams.toString()

    return stringifiedParams.length > 0
        ? `/api/projects/${projectId}/llm_skills/?${stringifiedParams}`
        : `/api/projects/${projectId}/llm_skills/`
}

export const llmSkillsList = async (
    projectId: string,
    params?: LlmSkillsListParams,
    options?: RequestInit
): Promise<PaginatedLLMSkillListListApi> => {
    return apiMutator<PaginatedLLMSkillListListApi>(getLlmSkillsListUrl(projectId, params), {
        ...options,
        method: 'GET',
    })
}

export const getLlmSkillsCreateUrl = (projectId: string) => {
    return `/api/projects/${projectId}/llm_skills/`
}

export const llmSkillsCreate = async (
    projectId: string,
    lLMSkillCreateApi: NonReadonly<LLMSkillCreateApi>,
    options?: RequestInit
): Promise<LLMSkillApi> => {
    return apiMutator<LLMSkillApi>(getLlmSkillsCreateUrl(projectId), {
        ...options,
        method: 'POST',
        headers: { 'Content-Type': 'application/json', ...options?.headers },
        body: JSON.stringify(lLMSkillCreateApi),
    })
}

export const getLlmSkillsBundleRetrieveUrl = (projectId: string, params?: LlmSkillsBundleRetrieveParams) => {
    const normalizedParams = new URLSearchParams()

    Object.entries(params || {}).forEach(([key, value]) => {
        if (value !== undefined) {
            normalizedParams.append(key, value === null ? 'null' : String(value))
        }
    })

    const stringifiedParams = normalizedParams.toString()

    return stringifiedParams.length > 0
        ? `/api/projects/${projectId}/llm_skills/bundle/?${stringifiedParams}`
        : `/api/projects/${projectId}/llm_skills/bundle/`
}

/**
 * One zip of the requesting user's store skills, for unpacking into a skills directory.
 */
export const llmSkillsBundleRetrieve = async (
    projectId: string,
    params?: LlmSkillsBundleRetrieveParams,
    options?: RequestInit
): Promise<Blob> => {
    return apiMutator<Blob>(getLlmSkillsBundleRetrieveUrl(projectId, params), {
        ...options,
        method: 'GET',
    })
}

export const getLlmSkillsByNamesCreateUrl = (projectId: string) => {
    return `/api/projects/${projectId}/llm_skills/by_names/`
}

/**
 * @summary Look up skills by exact name
 */
export const llmSkillsByNamesCreate = async (
    projectId: string,
    lLMSkillNamedLookupRequestApi: LLMSkillNamedLookupRequestApi,
    options?: RequestInit
): Promise<LLMSkillNamedLookupResponseApi> => {
    return apiMutator<LLMSkillNamedLookupResponseApi>(getLlmSkillsByNamesCreateUrl(projectId), {
        ...options,
        method: 'POST',
        headers: { 'Content-Type': 'application/json', ...options?.headers },
        body: JSON.stringify(lLMSkillNamedLookupRequestApi),
    })
}

export const getLlmSkillsImportCreateUrl = (projectId: string) => {
    return `/api/projects/${projectId}/llm_skills/import/`
}

export const llmSkillsImportCreate = async (
    projectId: string,
    lLMSkillImportApi: LLMSkillImportApi,
    options?: RequestInit
): Promise<LLMSkillApi> => {
    const formData = new FormData()
    formData.append(`file`, lLMSkillImportApi.file)

    return apiMutator<LLMSkillApi>(getLlmSkillsImportCreateUrl(projectId), {
        ...options,
        method: 'POST',
        body: formData,
    })
}

export const getLlmSkillsManifestsListUrl = (projectId: string, params?: LlmSkillsManifestsListParams) => {
    const normalizedParams = new URLSearchParams()

    Object.entries(params || {}).forEach(([key, value]) => {
        if (value !== undefined) {
            normalizedParams.append(key, value === null ? 'null' : String(value))
        }
    })

    const stringifiedParams = normalizedParams.toString()

    return stringifiedParams.length > 0
        ? `/api/projects/${projectId}/llm_skills/manifests/?${stringifiedParams}`
        : `/api/projects/${projectId}/llm_skills/manifests/`
}

/**
 * The resource manifest of the latest version of each skill, paged and filtered like the list.
 */
export const llmSkillsManifestsList = async (
    projectId: string,
    params?: LlmSkillsManifestsListParams,
    options?: RequestInit
): Promise<PaginatedLLMSkillManifestListApi> => {
    return apiMutator<PaginatedLLMSkillManifestListApi>(getLlmSkillsManifestsListUrl(projectId, params), {
        ...options,
        method: 'GET',
    })
}

export const getLlmSkillsMarketplaceInstallCommandRetrieveUrl = (projectId: string) => {
    return `/api/projects/${projectId}/llm_skills/marketplace/install-command/`
}

/**
 * Report whether the user already has a marketplace credential, without minting one.
 *
 * The token is unrecoverable, so an existing credential returns its mask only — the UI shows
 * "already connected, existing setups keep working" and offers an explicit rotate.
 */
export const llmSkillsMarketplaceInstallCommandRetrieve = async (
    projectId: string,
    options?: RequestInit
): Promise<LLMSkillMarketplaceCommandApi> => {
    return apiMutator<LLMSkillMarketplaceCommandApi>(getLlmSkillsMarketplaceInstallCommandRetrieveUrl(projectId), {
        ...options,
        method: 'GET',
    })
}

export const getLlmSkillsMarketplaceInstallCommandCreateUrl = (projectId: string) => {
    return `/api/projects/${projectId}/llm_skills/marketplace/install-command/`
}

/**
 * Mint the user's read-only marketplace credential (or rotate it) and return the install command.
 *
 * Per-user: rotating only ever invalidates this user's own credential, never a teammate's.
 */
export const llmSkillsMarketplaceInstallCommandCreate = async (
    projectId: string,
    lLMSkillMarketplaceIssueApi?: LLMSkillMarketplaceIssueApi,
    options?: RequestInit
): Promise<LLMSkillMarketplaceCommandApi> => {
    return apiMutator<LLMSkillMarketplaceCommandApi>(getLlmSkillsMarketplaceInstallCommandCreateUrl(projectId), {
        ...options,
        method: 'POST',
        headers: { 'Content-Type': 'application/json', ...options?.headers },
        body: JSON.stringify(lLMSkillMarketplaceIssueApi),
    })
}

export const getLlmSkillsNameRetrieveUrl = (
    projectId: string,
    skillName: string,
    params?: LlmSkillsNameRetrieveParams
) => {
    const normalizedParams = new URLSearchParams()

    Object.entries(params || {}).forEach(([key, value]) => {
        if (value !== undefined) {
            normalizedParams.append(key, value === null ? 'null' : String(value))
        }
    })

    const stringifiedParams = normalizedParams.toString()

    return stringifiedParams.length > 0
        ? `/api/projects/${projectId}/llm_skills/name/${skillName}/?${stringifiedParams}`
        : `/api/projects/${projectId}/llm_skills/name/${skillName}/`
}

export const llmSkillsNameRetrieve = async (
    projectId: string,
    skillName: string,
    params?: LlmSkillsNameRetrieveParams,
    options?: RequestInit
): Promise<LLMSkillApi> => {
    return apiMutator<LLMSkillApi>(getLlmSkillsNameRetrieveUrl(projectId, skillName, params), {
        ...options,
        method: 'GET',
    })
}

export const getLlmSkillsNamePartialUpdateUrl = (projectId: string, skillName: string) => {
    return `/api/projects/${projectId}/llm_skills/name/${skillName}/`
}

export const llmSkillsNamePartialUpdate = async (
    projectId: string,
    skillName: string,
    patchedLLMSkillPublishApi?: PatchedLLMSkillPublishApi,
    options?: RequestInit
): Promise<LLMSkillApi> => {
    return apiMutator<LLMSkillApi>(getLlmSkillsNamePartialUpdateUrl(projectId, skillName), {
        ...options,
        method: 'PATCH',
        headers: { 'Content-Type': 'application/json', ...options?.headers },
        body: JSON.stringify(patchedLLMSkillPublishApi),
    })
}

export const getLlmSkillsNameArchiveCreateUrl = (projectId: string, skillName: string) => {
    return `/api/projects/${projectId}/llm_skills/name/${skillName}/archive/`
}

export const llmSkillsNameArchiveCreate = async (
    projectId: string,
    skillName: string,
    options?: RequestInit
): Promise<void> => {
    return apiMutator<void>(getLlmSkillsNameArchiveCreateUrl(projectId, skillName), {
        ...options,
        method: 'POST',
    })
}

export const getLlmSkillsNameDuplicateCreateUrl = (projectId: string, skillName: string) => {
    return `/api/projects/${projectId}/llm_skills/name/${skillName}/duplicate/`
}

export const llmSkillsNameDuplicateCreate = async (
    projectId: string,
    skillName: string,
    lLMSkillDuplicateApi: LLMSkillDuplicateApi,
    options?: RequestInit
): Promise<LLMSkillApi> => {
    return apiMutator<LLMSkillApi>(getLlmSkillsNameDuplicateCreateUrl(projectId, skillName), {
        ...options,
        method: 'POST',
        headers: { 'Content-Type': 'application/json', ...options?.headers },
        body: JSON.stringify(lLMSkillDuplicateApi),
    })
}

export const getLlmSkillsNameExportRetrieveUrl = (
    projectId: string,
    skillName: string,
    params?: LlmSkillsNameExportRetrieveParams
) => {
    const normalizedParams = new URLSearchParams()

    Object.entries(params || {}).forEach(([key, value]) => {
        if (value !== undefined) {
            normalizedParams.append(key, value === null ? 'null' : String(value))
        }
    })

    const stringifiedParams = normalizedParams.toString()

    return stringifiedParams.length > 0
        ? `/api/projects/${projectId}/llm_skills/name/${skillName}/export/?${stringifiedParams}`
        : `/api/projects/${projectId}/llm_skills/name/${skillName}/export/`
}

export const llmSkillsNameExportRetrieve = async (
    projectId: string,
    skillName: string,
    params?: LlmSkillsNameExportRetrieveParams,
    options?: RequestInit
): Promise<Blob> => {
    return apiMutator<Blob>(getLlmSkillsNameExportRetrieveUrl(projectId, skillName, params), {
        ...options,
        method: 'GET',
    })
}

export const getLlmSkillsNameFilesCreateUrl = (projectId: string, skillName: string) => {
    return `/api/projects/${projectId}/llm_skills/name/${skillName}/files/`
}

export const llmSkillsNameFilesCreate = async (
    projectId: string,
    skillName: string,
    lLMSkillFileCreateApi: LLMSkillFileCreateApi,
    options?: RequestInit
): Promise<LLMSkillApi> => {
    return apiMutator<LLMSkillApi>(getLlmSkillsNameFilesCreateUrl(projectId, skillName), {
        ...options,
        method: 'POST',
        headers: { 'Content-Type': 'application/json', ...options?.headers },
        body: JSON.stringify(lLMSkillFileCreateApi),
    })
}

export const getLlmSkillsNameFilesRenameCreateUrl = (projectId: string, skillName: string) => {
    return `/api/projects/${projectId}/llm_skills/name/${skillName}/files-rename/`
}

export const llmSkillsNameFilesRenameCreate = async (
    projectId: string,
    skillName: string,
    lLMSkillFileRenameApi: LLMSkillFileRenameApi,
    options?: RequestInit
): Promise<LLMSkillApi> => {
    return apiMutator<LLMSkillApi>(getLlmSkillsNameFilesRenameCreateUrl(projectId, skillName), {
        ...options,
        method: 'POST',
        headers: { 'Content-Type': 'application/json', ...options?.headers },
        body: JSON.stringify(lLMSkillFileRenameApi),
    })
}

export const getLlmSkillsNameFilesRetrieveUrl = (
    projectId: string,
    skillName: string,
    filePath: string,
    params?: LlmSkillsNameFilesRetrieveParams
) => {
    const normalizedParams = new URLSearchParams()

    Object.entries(params || {}).forEach(([key, value]) => {
        if (value !== undefined) {
            normalizedParams.append(key, value === null ? 'null' : String(value))
        }
    })

    const stringifiedParams = normalizedParams.toString()

    return stringifiedParams.length > 0
        ? `/api/projects/${projectId}/llm_skills/name/${skillName}/files/${filePath}/?${stringifiedParams}`
        : `/api/projects/${projectId}/llm_skills/name/${skillName}/files/${filePath}/`
}

export const llmSkillsNameFilesRetrieve = async (
    projectId: string,
    skillName: string,
    filePath: string,
    params?: LlmSkillsNameFilesRetrieveParams,
    options?: RequestInit
): Promise<LLMSkillFileApi> => {
    return apiMutator<LLMSkillFileApi>(getLlmSkillsNameFilesRetrieveUrl(projectId, skillName, filePath, params), {
        ...options,
        method: 'GET',
    })
}

export const getLlmSkillsNameFilesDestroyUrl = (
    projectId: string,
    skillName: string,
    filePath: string,
    params?: LlmSkillsNameFilesDestroyParams
) => {
    const normalizedParams = new URLSearchParams()

    Object.entries(params || {}).forEach(([key, value]) => {
        if (value !== undefined) {
            normalizedParams.append(key, value === null ? 'null' : String(value))
        }
    })

    const stringifiedParams = normalizedParams.toString()

    return stringifiedParams.length > 0
        ? `/api/projects/${projectId}/llm_skills/name/${skillName}/files/${filePath}/?${stringifiedParams}`
        : `/api/projects/${projectId}/llm_skills/name/${skillName}/files/${filePath}/`
}

export const llmSkillsNameFilesDestroy = async (
    projectId: string,
    skillName: string,
    filePath: string,
    params?: LlmSkillsNameFilesDestroyParams,
    options?: RequestInit
): Promise<LLMSkillApi> => {
    return apiMutator<LLMSkillApi>(getLlmSkillsNameFilesDestroyUrl(projectId, skillName, filePath, params), {
        ...options,
        method: 'DELETE',
    })
}

export const getLlmSkillsNameManifestRetrieveUrl = (
    projectId: string,
    skillName: string,
    params?: LlmSkillsNameManifestRetrieveParams
) => {
    const normalizedParams = new URLSearchParams()

    Object.entries(params || {}).forEach(([key, value]) => {
        if (value !== undefined) {
            normalizedParams.append(key, value === null ? 'null' : String(value))
        }
    })

    const stringifiedParams = normalizedParams.toString()

    return stringifiedParams.length > 0
        ? `/api/projects/${projectId}/llm_skills/name/${skillName}/manifest/?${stringifiedParams}`
        : `/api/projects/${projectId}/llm_skills/name/${skillName}/manifest/`
}

/**
 * Every file of one skill with the digest and size of the bytes the store serves for it.
 *
 * Answers an unservable skill with 200 too, so a caller can log why it skips the skill.
 */
export const llmSkillsNameManifestRetrieve = async (
    projectId: string,
    skillName: string,
    params?: LlmSkillsNameManifestRetrieveParams,
    options?: RequestInit
): Promise<LLMSkillManifestApi> => {
    return apiMutator<LLMSkillManifestApi>(getLlmSkillsNameManifestRetrieveUrl(projectId, skillName, params), {
        ...options,
        method: 'GET',
    })
}

export const getLlmSkillsNamePublishCommunityCreateUrl = (projectId: string, skillName: string) => {
    return `/api/projects/${projectId}/llm_skills/name/${skillName}/publish-community/`
}

export const llmSkillsNamePublishCommunityCreate = async (
    projectId: string,
    skillName: string,
    lLMSkillPublishToCommunityApi: LLMSkillPublishToCommunityApi,
    options?: RequestInit
): Promise<CommunitySkillPublishResultApi> => {
    return apiMutator<CommunitySkillPublishResultApi>(getLlmSkillsNamePublishCommunityCreateUrl(projectId, skillName), {
        ...options,
        method: 'POST',
        headers: { 'Content-Type': 'application/json', ...options?.headers },
        body: JSON.stringify(lLMSkillPublishToCommunityApi),
    })
}

export const getLlmSkillsNameRenameCreateUrl = (projectId: string, skillName: string) => {
    return `/api/projects/${projectId}/llm_skills/name/${skillName}/rename/`
}

export const llmSkillsNameRenameCreate = async (
    projectId: string,
    skillName: string,
    lLMSkillRenameApi: LLMSkillRenameApi,
    options?: RequestInit
): Promise<LLMSkillApi> => {
    return apiMutator<LLMSkillApi>(getLlmSkillsNameRenameCreateUrl(projectId, skillName), {
        ...options,
        method: 'POST',
        headers: { 'Content-Type': 'application/json', ...options?.headers },
        body: JSON.stringify(lLMSkillRenameApi),
    })
}

export const getLlmSkillsNameSkillMdRetrieveUrl = (
    projectId: string,
    skillName: string,
    params?: LlmSkillsNameSkillMdRetrieveParams
) => {
    const normalizedParams = new URLSearchParams()

    Object.entries(params || {}).forEach(([key, value]) => {
        if (value !== undefined) {
            normalizedParams.append(key, value === null ? 'null' : String(value))
        }
    })

    const stringifiedParams = normalizedParams.toString()

    return stringifiedParams.length > 0
        ? `/api/projects/${projectId}/llm_skills/name/${skillName}/skill-md/?${stringifiedParams}`
        : `/api/projects/${projectId}/llm_skills/name/${skillName}/skill-md/`
}

/**
 * The rendered SKILL.md plus its frontmatter as JSON, for a host that serves the file.
 *
 * Both halves come from one renderer, so a digest a client takes over ``content`` still
 * describes the fields it reads from ``frontmatter``.
 */
export const llmSkillsNameSkillMdRetrieve = async (
    projectId: string,
    skillName: string,
    params?: LlmSkillsNameSkillMdRetrieveParams,
    options?: RequestInit
): Promise<LLMSkillMarkdownApi> => {
    return apiMutator<LLMSkillMarkdownApi>(getLlmSkillsNameSkillMdRetrieveUrl(projectId, skillName, params), {
        ...options,
        method: 'GET',
    })
}

export const getLlmSkillsResolveNameRetrieveUrl = (
    projectId: string,
    skillName: string,
    params?: LlmSkillsResolveNameRetrieveParams
) => {
    const normalizedParams = new URLSearchParams()

    Object.entries(params || {}).forEach(([key, value]) => {
        if (value !== undefined) {
            normalizedParams.append(key, value === null ? 'null' : String(value))
        }
    })

    const stringifiedParams = normalizedParams.toString()

    return stringifiedParams.length > 0
        ? `/api/projects/${projectId}/llm_skills/resolve/name/${skillName}/?${stringifiedParams}`
        : `/api/projects/${projectId}/llm_skills/resolve/name/${skillName}/`
}

export const llmSkillsResolveNameRetrieve = async (
    projectId: string,
    skillName: string,
    params?: LlmSkillsResolveNameRetrieveParams,
    options?: RequestInit
): Promise<LLMSkillResolveResponseApi> => {
    return apiMutator<LLMSkillResolveResponseApi>(getLlmSkillsResolveNameRetrieveUrl(projectId, skillName, params), {
        ...options,
        method: 'GET',
    })
}

export const getLlmSkillsSearchRetrieveUrl = (projectId: string, params: LlmSkillsSearchRetrieveParams) => {
    const normalizedParams = new URLSearchParams()

    Object.entries(params || {}).forEach(([key, value]) => {
        if (value !== undefined) {
            normalizedParams.append(key, value === null ? 'null' : String(value))
        }
    })

    const stringifiedParams = normalizedParams.toString()

    return stringifiedParams.length > 0
        ? `/api/projects/${projectId}/llm_skills/search/?${stringifiedParams}`
        : `/api/projects/${projectId}/llm_skills/search/`
}

export const llmSkillsSearchRetrieve = async (
    projectId: string,
    params: LlmSkillsSearchRetrieveParams,
    options?: RequestInit
): Promise<LLMSkillSearchResponseApi> => {
    return apiMutator<LLMSkillSearchResponseApi>(getLlmSkillsSearchRetrieveUrl(projectId, params), {
        ...options,
        method: 'GET',
    })
}
