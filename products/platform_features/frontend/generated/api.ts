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
    ActivityLogApi,
    ActivityLogListParams,
    AdvancedActivityLogsListParams,
    ApprovalPoliciesListParams,
    ApprovalPolicyApi,
    AvailableFiltersResponseApi,
    ChangeRequestApi,
    ChangeRequestApproveApi,
    ChangeRequestDecisionResponseApi,
    ChangeRequestRejectApi,
    ChangeRequestsListParams,
    CommentApi,
    CommentSlackThreadApi,
    CommentsListParams,
    DiagnosticReportApi,
    LinkSlackThreadApi,
    ListParams,
    MemberOffboardingResourceApi,
    MemberScopedApiKeysApi,
    MembersInOtherListParams,
    MembersListParams,
    OrganizationAIAccessRequestResponseApi,
    OrganizationApi,
    OrganizationDataFreshnessApi,
    OrganizationMemberApi,
    OrganizationMemberGithubLoginApi,
    OrganizationPersonalAPIKeyActionResultApi,
    OrganizationPersonalAPIKeyBulkActionResultApi,
    OrganizationPersonalAPIKeyRollAllRequestApi,
    OrganizationRemoveBlockedMembersResponseApi,
    PaginatedActivityLogListApi,
    PaginatedApprovalPolicyListApi,
    PaginatedChangeRequestListApi,
    PaginatedCommentListApi,
    PaginatedOrganizationListApi,
    PaginatedOrganizationMemberListApi,
    PaginatedOrganizationPersonalAPIKeyListApi,
    PaginatedRoleListApi,
    PaginatedRoleMembershipListApi,
    PaginatedUserBasicListApi,
    PatchedApprovalPolicyApi,
    PatchedCommentApi,
    PatchedOrganizationApi,
    PatchedOrganizationMemberApi,
    PatchedPinnedSceneTabsApi,
    PatchedProxyRecordUpdateApi,
    PatchedRoleApi,
    PatchedUserFacetSettingsApi,
    PersonalApiKeysListParams,
    PinnedSceneTabsApi,
    ProxyRecordApi,
    ProxyRecordListResponseApi,
    RoleApi,
    RoleMembershipApi,
    RolesListParams,
    RolesRoleMembershipsListParams,
    SendCommentToSlackApi,
    UserFacetSettingsApi,
    UserFacetSettingsPartialUpdateParams,
    UserFacetSettingsRetrieveParams,
    WelcomeResponseApi,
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

export const getListUrl = (params?: ListParams) => {
    const normalizedParams = new URLSearchParams()

    Object.entries(params || {}).forEach(([key, value]) => {
        if (value !== undefined) {
            normalizedParams.append(key, value === null ? 'null' : String(value))
        }
    })

    const stringifiedParams = normalizedParams.toString()

    return stringifiedParams.length > 0 ? `/api/organizations/?${stringifiedParams}` : `/api/organizations/`
}

export const list = async (params?: ListParams, options?: RequestInit): Promise<PaginatedOrganizationListApi> => {
    return apiMutator<PaginatedOrganizationListApi>(getListUrl(params), {
        ...options,
        method: 'GET',
    })
}

export const getCreateUrl = () => {
    return `/api/organizations/`
}

export const create = async (
    organizationApi: NonReadonly<OrganizationApi>,
    options?: RequestInit
): Promise<OrganizationApi> => {
    return apiMutator<OrganizationApi>(getCreateUrl(), {
        ...options,
        method: 'POST',
        headers: { 'Content-Type': 'application/json', ...options?.headers },
        body: JSON.stringify(organizationApi),
    })
}

export const getRetrieveUrl = (id: string) => {
    return `/api/organizations/${id}/`
}

export const retrieve = async (id: string, options?: RequestInit): Promise<OrganizationApi> => {
    return apiMutator<OrganizationApi>(getRetrieveUrl(id), {
        ...options,
        method: 'GET',
    })
}

export const getUpdateUrl = (id: string) => {
    return `/api/organizations/${id}/`
}

export const update = async (
    id: string,
    organizationApi: NonReadonly<OrganizationApi>,
    options?: RequestInit
): Promise<OrganizationApi> => {
    return apiMutator<OrganizationApi>(getUpdateUrl(id), {
        ...options,
        method: 'PUT',
        headers: { 'Content-Type': 'application/json', ...options?.headers },
        body: JSON.stringify(organizationApi),
    })
}

export const getPartialUpdateUrl = (id: string) => {
    return `/api/organizations/${id}/`
}

export const partialUpdate = async (
    id: string,
    patchedOrganizationApi?: NonReadonly<PatchedOrganizationApi>,
    options?: RequestInit
): Promise<OrganizationApi> => {
    return apiMutator<OrganizationApi>(getPartialUpdateUrl(id), {
        ...options,
        method: 'PATCH',
        headers: { 'Content-Type': 'application/json', ...options?.headers },
        body: JSON.stringify(patchedOrganizationApi),
    })
}

export const getDestroyUrl = (id: string) => {
    return `/api/organizations/${id}/`
}

export const destroy = async (id: string, options?: RequestInit): Promise<void> => {
    return apiMutator<void>(getDestroyUrl(id), {
        ...options,
        method: 'DELETE',
    })
}

export const getRemoveBlockedMembersAndEnforceVerifiedDomainsCreateUrl = (id: string) => {
    return `/api/organizations/${id}/remove_blocked_members_and_enforce_verified_domains/`
}

/**
 * Remove the members whose email domain is outside the organization's verified domains and turn
 * `enforce_verified_domains` on, in one transaction. Owners are never removed; they keep gated
 * access and can disable the setting themselves. Admin only.
 *
 * Use this only when the caller has confirmed the removals. To turn the setting on without
 * touching memberships, PATCH `enforce_verified_domains` on the organization instead.
 */
export const removeBlockedMembersAndEnforceVerifiedDomainsCreate = async (
    id: string,
    options?: RequestInit
): Promise<OrganizationRemoveBlockedMembersResponseApi> => {
    return apiMutator<OrganizationRemoveBlockedMembersResponseApi>(
        getRemoveBlockedMembersAndEnforceVerifiedDomainsCreateUrl(id),
        {
            ...options,
            method: 'POST',
        }
    )
}

export const getRequestAiAccessCreateUrl = (id: string) => {
    return `/api/organizations/${id}/request_ai_access/`
}

/**
 * Notify organization admins that a member is requesting PostHog AI be enabled.
 */
export const requestAiAccessCreate = async (
    id: string,
    options?: RequestInit
): Promise<OrganizationAIAccessRequestResponseApi> => {
    return apiMutator<OrganizationAIAccessRequestResponseApi>(getRequestAiAccessCreateUrl(id), {
        ...options,
        method: 'POST',
    })
}

export const getTeamsDataFreshnessRetrieveUrl = (id: string) => {
    return `/api/organizations/${id}/teams/data_freshness/`
}

/**
 * When each project in the organization last received data, broken down by kind of data.
 */
export const teamsDataFreshnessRetrieve = async (
    id: string,
    options?: RequestInit
): Promise<OrganizationDataFreshnessApi> => {
    return apiMutator<OrganizationDataFreshnessApi>(getTeamsDataFreshnessRetrieveUrl(id), {
        ...options,
        method: 'GET',
    })
}

export const getMembersListUrl = (organizationId: string, params?: MembersListParams) => {
    const normalizedParams = new URLSearchParams()

    Object.entries(params || {}).forEach(([key, value]) => {
        if (value !== undefined) {
            normalizedParams.append(key, value === null ? 'null' : String(value))
        }
    })

    const stringifiedParams = normalizedParams.toString()

    return stringifiedParams.length > 0
        ? `/api/organizations/${organizationId}/members/?${stringifiedParams}`
        : `/api/organizations/${organizationId}/members/`
}

export const membersList = async (
    organizationId: string,
    params?: MembersListParams,
    options?: RequestInit
): Promise<PaginatedOrganizationMemberListApi> => {
    return apiMutator<PaginatedOrganizationMemberListApi>(getMembersListUrl(organizationId, params), {
        ...options,
        method: 'GET',
    })
}

export const getMembersUpdateUrl = (organizationId: string, userUuid: string) => {
    return `/api/organizations/${organizationId}/members/${userUuid}/`
}

export const membersUpdate = async (
    organizationId: string,
    userUuid: string,
    organizationMemberApi?: NonReadonly<OrganizationMemberApi>,
    options?: RequestInit
): Promise<OrganizationMemberApi> => {
    return apiMutator<OrganizationMemberApi>(getMembersUpdateUrl(organizationId, userUuid), {
        ...options,
        method: 'PUT',
        headers: { 'Content-Type': 'application/json', ...options?.headers },
        body: JSON.stringify(organizationMemberApi),
    })
}

export const getMembersPartialUpdateUrl = (organizationId: string, userUuid: string) => {
    return `/api/organizations/${organizationId}/members/${userUuid}/`
}

export const membersPartialUpdate = async (
    organizationId: string,
    userUuid: string,
    patchedOrganizationMemberApi?: NonReadonly<PatchedOrganizationMemberApi>,
    options?: RequestInit
): Promise<OrganizationMemberApi> => {
    return apiMutator<OrganizationMemberApi>(getMembersPartialUpdateUrl(organizationId, userUuid), {
        ...options,
        method: 'PATCH',
        headers: { 'Content-Type': 'application/json', ...options?.headers },
        body: JSON.stringify(patchedOrganizationMemberApi),
    })
}

export const getMembersDestroyUrl = (organizationId: string, userUuid: string) => {
    return `/api/organizations/${organizationId}/members/${userUuid}/`
}

export const membersDestroy = async (
    organizationId: string,
    userUuid: string,
    options?: RequestInit
): Promise<void> => {
    return apiMutator<void>(getMembersDestroyUrl(organizationId, userUuid), {
        ...options,
        method: 'DELETE',
    })
}

export const getMembersGithubLoginRetrieveUrl = (organizationId: string, userUuid: string) => {
    return `/api/organizations/${organizationId}/members/${userUuid}/github_login/`
}

export const membersGithubLoginRetrieve = async (
    organizationId: string,
    userUuid: string,
    options?: RequestInit
): Promise<OrganizationMemberGithubLoginApi> => {
    return apiMutator<OrganizationMemberGithubLoginApi>(getMembersGithubLoginRetrieveUrl(organizationId, userUuid), {
        ...options,
        method: 'GET',
    })
}

export const getMembersOffboardingPreviewRetrieveUrl = (organizationId: string, userUuid: string) => {
    return `/api/organizations/${organizationId}/members/${userUuid}/offboarding_preview/`
}

export const membersOffboardingPreviewRetrieve = async (
    organizationId: string,
    userUuid: string,
    options?: RequestInit
): Promise<MemberOffboardingResourceApi[]> => {
    return apiMutator<MemberOffboardingResourceApi[]>(
        getMembersOffboardingPreviewRetrieveUrl(organizationId, userUuid),
        {
            ...options,
            method: 'GET',
        }
    )
}

export const getMembersScopedApiKeysRetrieveUrl = (organizationId: string, userUuid: string) => {
    return `/api/organizations/${organizationId}/members/${userUuid}/scoped_api_keys/`
}

export const membersScopedApiKeysRetrieve = async (
    organizationId: string,
    userUuid: string,
    options?: RequestInit
): Promise<MemberScopedApiKeysApi> => {
    return apiMutator<MemberScopedApiKeysApi>(getMembersScopedApiKeysRetrieveUrl(organizationId, userUuid), {
        ...options,
        method: 'GET',
    })
}

export const getMembersInOtherListUrl = (organizationId: string, params?: MembersInOtherListParams) => {
    const normalizedParams = new URLSearchParams()

    Object.entries(params || {}).forEach(([key, value]) => {
        if (value !== undefined) {
            normalizedParams.append(key, value === null ? 'null' : String(value))
        }
    })

    const stringifiedParams = normalizedParams.toString()

    return stringifiedParams.length > 0
        ? `/api/organizations/${organizationId}/members/in_other_organizations/?${stringifiedParams}`
        : `/api/organizations/${organizationId}/members/in_other_organizations/`
}

/**
 * Members of this organization who also belong to at least one other organization. Admins and owners only, on plans with member governance.
 */
export const membersInOtherList = async (
    organizationId: string,
    params?: MembersInOtherListParams,
    options?: RequestInit
): Promise<PaginatedUserBasicListApi> => {
    return apiMutator<PaginatedUserBasicListApi>(getMembersInOtherListUrl(organizationId, params), {
        ...options,
        method: 'GET',
    })
}

export const getPersonalApiKeysListUrl = (organizationId: string, params?: PersonalApiKeysListParams) => {
    const normalizedParams = new URLSearchParams()

    Object.entries(params || {}).forEach(([key, value]) => {
        if (value !== undefined) {
            normalizedParams.append(key, value === null ? 'null' : String(value))
        }
    })

    const stringifiedParams = normalizedParams.toString()

    return stringifiedParams.length > 0
        ? `/api/organizations/${organizationId}/personal_api_keys/?${stringifiedParams}`
        : `/api/organizations/${organizationId}/personal_api_keys/`
}

export const personalApiKeysList = async (
    organizationId: string,
    params?: PersonalApiKeysListParams,
    options?: RequestInit
): Promise<PaginatedOrganizationPersonalAPIKeyListApi> => {
    return apiMutator<PaginatedOrganizationPersonalAPIKeyListApi>(getPersonalApiKeysListUrl(organizationId, params), {
        ...options,
        method: 'GET',
    })
}

export const getOrganizationPersonalApiKeysRevokeUrl = (organizationId: string, id: string) => {
    return `/api/organizations/${organizationId}/personal_api_keys/${id}/revoke/`
}

export const organizationPersonalApiKeysRevoke = async (
    organizationId: string,
    id: string,
    options?: RequestInit
): Promise<OrganizationPersonalAPIKeyActionResultApi> => {
    return apiMutator<OrganizationPersonalAPIKeyActionResultApi>(
        getOrganizationPersonalApiKeysRevokeUrl(organizationId, id),
        {
            ...options,
            method: 'POST',
        }
    )
}

export const getOrganizationPersonalApiKeysRollUrl = (organizationId: string, id: string) => {
    return `/api/organizations/${organizationId}/personal_api_keys/${id}/roll/`
}

export const organizationPersonalApiKeysRoll = async (
    organizationId: string,
    id: string,
    options?: RequestInit
): Promise<OrganizationPersonalAPIKeyActionResultApi> => {
    return apiMutator<OrganizationPersonalAPIKeyActionResultApi>(
        getOrganizationPersonalApiKeysRollUrl(organizationId, id),
        {
            ...options,
            method: 'POST',
        }
    )
}

export const getOrganizationPersonalApiKeysRevokeAllUrl = (organizationId: string) => {
    return `/api/organizations/${organizationId}/personal_api_keys/revoke_all/`
}

export const organizationPersonalApiKeysRevokeAll = async (
    organizationId: string,
    options?: RequestInit
): Promise<OrganizationPersonalAPIKeyBulkActionResultApi> => {
    return apiMutator<OrganizationPersonalAPIKeyBulkActionResultApi>(
        getOrganizationPersonalApiKeysRevokeAllUrl(organizationId),
        {
            ...options,
            method: 'POST',
        }
    )
}

export const getOrganizationPersonalApiKeysRollAllUrl = (organizationId: string) => {
    return `/api/organizations/${organizationId}/personal_api_keys/roll_all/`
}

export const organizationPersonalApiKeysRollAll = async (
    organizationId: string,
    organizationPersonalAPIKeyRollAllRequestApi?: OrganizationPersonalAPIKeyRollAllRequestApi,
    options?: RequestInit
): Promise<OrganizationPersonalAPIKeyBulkActionResultApi> => {
    return apiMutator<OrganizationPersonalAPIKeyBulkActionResultApi>(
        getOrganizationPersonalApiKeysRollAllUrl(organizationId),
        {
            ...options,
            method: 'POST',
            headers: { 'Content-Type': 'application/json', ...options?.headers },
            body: JSON.stringify(organizationPersonalAPIKeyRollAllRequestApi),
        }
    )
}

export const getProxyRecordsListUrl = (organizationId: string) => {
    return `/api/organizations/${organizationId}/proxy_records/`
}

/**
 * List all reverse proxies configured for the organization. Returns proxy records along with the maximum number allowed by the current plan.
 */
export const proxyRecordsList = async (
    organizationId: string,
    options?: RequestInit
): Promise<ProxyRecordListResponseApi> => {
    return apiMutator<ProxyRecordListResponseApi>(getProxyRecordsListUrl(organizationId), {
        ...options,
        method: 'GET',
    })
}

export const getProxyRecordsCreateUrl = (organizationId: string) => {
    return `/api/organizations/${organizationId}/proxy_records/`
}

/**
 * Create a new managed reverse proxy. Provide the domain you want to proxy through. The response includes the CNAME target you need to add as a DNS record. Once the CNAME is configured, the proxy will be automatically verified and provisioned.
 */
export const proxyRecordsCreate = async (
    organizationId: string,
    proxyRecordApi: NonReadonly<ProxyRecordApi>,
    options?: RequestInit
): Promise<ProxyRecordApi> => {
    return apiMutator<ProxyRecordApi>(getProxyRecordsCreateUrl(organizationId), {
        ...options,
        method: 'POST',
        headers: { 'Content-Type': 'application/json', ...options?.headers },
        body: JSON.stringify(proxyRecordApi),
    })
}

export const getProxyRecordsRetrieveUrl = (organizationId: string, id: string) => {
    return `/api/organizations/${organizationId}/proxy_records/${id}/`
}

/**
 * Get details of a specific reverse proxy by ID. Returns the full configuration including domain, CNAME target, and current provisioning status.
 */
export const proxyRecordsRetrieve = async (
    organizationId: string,
    id: string,
    options?: RequestInit
): Promise<ProxyRecordApi> => {
    return apiMutator<ProxyRecordApi>(getProxyRecordsRetrieveUrl(organizationId, id), {
        ...options,
        method: 'GET',
    })
}

export const getProxyRecordsPartialUpdateUrl = (organizationId: string, id: string) => {
    return `/api/organizations/${organizationId}/proxy_records/${id}/`
}

/**
 * Set or clear the HTTPS redirect for requests to the managed proxy domain root.
 */
export const proxyRecordsPartialUpdate = async (
    organizationId: string,
    id: string,
    patchedProxyRecordUpdateApi?: PatchedProxyRecordUpdateApi,
    options?: RequestInit
): Promise<ProxyRecordApi> => {
    return apiMutator<ProxyRecordApi>(getProxyRecordsPartialUpdateUrl(organizationId, id), {
        ...options,
        method: 'PATCH',
        headers: { 'Content-Type': 'application/json', ...options?.headers },
        body: JSON.stringify(patchedProxyRecordUpdateApi),
    })
}

export const getProxyRecordsDestroyUrl = (organizationId: string, id: string) => {
    return `/api/organizations/${organizationId}/proxy_records/${id}/`
}

/**
 * Delete a reverse proxy. For proxies in 'waiting', 'erroring', or 'timed_out' status, the record is deleted immediately. For active proxies, a deletion workflow is started to clean up the provisioned infrastructure.
 */
export const proxyRecordsDestroy = async (organizationId: string, id: string, options?: RequestInit): Promise<void> => {
    return apiMutator<void>(getProxyRecordsDestroyUrl(organizationId, id), {
        ...options,
        method: 'DELETE',
    })
}

export const getProxyRecordsDiagnoseCreateUrl = (organizationId: string, id: string) => {
    return `/api/organizations/${organizationId}/proxy_records/${id}/diagnose/`
}

/**
 * Run a deep diagnostic on a reverse proxy. Inspects DNS CNAME alignment, the certificate provider's hostname state, CAA records walked up the customer's DNS tree, HTTP-01 challenge reachability, a live event probe, and certificate expiry. Returns a structured report with each check's status and concrete remediation steps (e.g. exact DNS records to add). Use this to debug why a proxy is stuck or erroring.
 */
export const proxyRecordsDiagnoseCreate = async (
    organizationId: string,
    id: string,
    options?: RequestInit
): Promise<DiagnosticReportApi> => {
    return apiMutator<DiagnosticReportApi>(getProxyRecordsDiagnoseCreateUrl(organizationId, id), {
        ...options,
        method: 'POST',
    })
}

export const getProxyRecordsRetryCreateUrl = (organizationId: string, id: string) => {
    return `/api/organizations/${organizationId}/proxy_records/${id}/retry/`
}

/**
 * Retry provisioning a failed reverse proxy. Only available for proxies in 'erroring' or 'timed_out' status. Resets the proxy to 'waiting' status and restarts the provisioning workflow.
 */
export const proxyRecordsRetryCreate = async (
    organizationId: string,
    id: string,
    options?: RequestInit
): Promise<ProxyRecordApi> => {
    return apiMutator<ProxyRecordApi>(getProxyRecordsRetryCreateUrl(organizationId, id), {
        ...options,
        method: 'POST',
    })
}

export const getRolesListUrl = (organizationId: string, params?: RolesListParams) => {
    const normalizedParams = new URLSearchParams()

    Object.entries(params || {}).forEach(([key, value]) => {
        if (value !== undefined) {
            normalizedParams.append(key, value === null ? 'null' : String(value))
        }
    })

    const stringifiedParams = normalizedParams.toString()

    return stringifiedParams.length > 0
        ? `/api/organizations/${organizationId}/roles/?${stringifiedParams}`
        : `/api/organizations/${organizationId}/roles/`
}

/**
 * Role endpoints disclose member records, so they scope them the same way the members list
 * does when the org restricts member list visibility.
 */
export const rolesList = async (
    organizationId: string,
    params?: RolesListParams,
    options?: RequestInit
): Promise<PaginatedRoleListApi> => {
    return apiMutator<PaginatedRoleListApi>(getRolesListUrl(organizationId, params), {
        ...options,
        method: 'GET',
    })
}

export const getRolesCreateUrl = (organizationId: string) => {
    return `/api/organizations/${organizationId}/roles/`
}

/**
 * Role endpoints disclose member records, so they scope them the same way the members list
 * does when the org restricts member list visibility.
 */
export const rolesCreate = async (
    organizationId: string,
    roleApi: NonReadonly<RoleApi>,
    options?: RequestInit
): Promise<RoleApi> => {
    return apiMutator<RoleApi>(getRolesCreateUrl(organizationId), {
        ...options,
        method: 'POST',
        headers: { 'Content-Type': 'application/json', ...options?.headers },
        body: JSON.stringify(roleApi),
    })
}

export const getRolesRetrieveUrl = (organizationId: string, id: string) => {
    return `/api/organizations/${organizationId}/roles/${id}/`
}

/**
 * Role endpoints disclose member records, so they scope them the same way the members list
 * does when the org restricts member list visibility.
 */
export const rolesRetrieve = async (organizationId: string, id: string, options?: RequestInit): Promise<RoleApi> => {
    return apiMutator<RoleApi>(getRolesRetrieveUrl(organizationId, id), {
        ...options,
        method: 'GET',
    })
}

export const getRolesUpdateUrl = (organizationId: string, id: string) => {
    return `/api/organizations/${organizationId}/roles/${id}/`
}

/**
 * Role endpoints disclose member records, so they scope them the same way the members list
 * does when the org restricts member list visibility.
 */
export const rolesUpdate = async (
    organizationId: string,
    id: string,
    roleApi: NonReadonly<RoleApi>,
    options?: RequestInit
): Promise<RoleApi> => {
    return apiMutator<RoleApi>(getRolesUpdateUrl(organizationId, id), {
        ...options,
        method: 'PUT',
        headers: { 'Content-Type': 'application/json', ...options?.headers },
        body: JSON.stringify(roleApi),
    })
}

export const getRolesPartialUpdateUrl = (organizationId: string, id: string) => {
    return `/api/organizations/${organizationId}/roles/${id}/`
}

/**
 * Role endpoints disclose member records, so they scope them the same way the members list
 * does when the org restricts member list visibility.
 */
export const rolesPartialUpdate = async (
    organizationId: string,
    id: string,
    patchedRoleApi?: NonReadonly<PatchedRoleApi>,
    options?: RequestInit
): Promise<RoleApi> => {
    return apiMutator<RoleApi>(getRolesPartialUpdateUrl(organizationId, id), {
        ...options,
        method: 'PATCH',
        headers: { 'Content-Type': 'application/json', ...options?.headers },
        body: JSON.stringify(patchedRoleApi),
    })
}

export const getRolesDestroyUrl = (organizationId: string, id: string) => {
    return `/api/organizations/${organizationId}/roles/${id}/`
}

/**
 * Role endpoints disclose member records, so they scope them the same way the members list
 * does when the org restricts member list visibility.
 */
export const rolesDestroy = async (organizationId: string, id: string, options?: RequestInit): Promise<void> => {
    return apiMutator<void>(getRolesDestroyUrl(organizationId, id), {
        ...options,
        method: 'DELETE',
    })
}

export const getRolesRoleMembershipsListUrl = (
    organizationId: string,
    roleId: string,
    params?: RolesRoleMembershipsListParams
) => {
    const normalizedParams = new URLSearchParams()

    Object.entries(params || {}).forEach(([key, value]) => {
        if (value !== undefined) {
            normalizedParams.append(key, value === null ? 'null' : String(value))
        }
    })

    const stringifiedParams = normalizedParams.toString()

    return stringifiedParams.length > 0
        ? `/api/organizations/${organizationId}/roles/${roleId}/role_memberships/?${stringifiedParams}`
        : `/api/organizations/${organizationId}/roles/${roleId}/role_memberships/`
}

/**
 * Role endpoints disclose member records, so they scope them the same way the members list
 * does when the org restricts member list visibility.
 */
export const rolesRoleMembershipsList = async (
    organizationId: string,
    roleId: string,
    params?: RolesRoleMembershipsListParams,
    options?: RequestInit
): Promise<PaginatedRoleMembershipListApi> => {
    return apiMutator<PaginatedRoleMembershipListApi>(getRolesRoleMembershipsListUrl(organizationId, roleId, params), {
        ...options,
        method: 'GET',
    })
}

export const getRolesRoleMembershipsCreateUrl = (organizationId: string, roleId: string) => {
    return `/api/organizations/${organizationId}/roles/${roleId}/role_memberships/`
}

/**
 * Role endpoints disclose member records, so they scope them the same way the members list
 * does when the org restricts member list visibility.
 */
export const rolesRoleMembershipsCreate = async (
    organizationId: string,
    roleId: string,
    roleMembershipApi: NonReadonly<RoleMembershipApi>,
    options?: RequestInit
): Promise<RoleMembershipApi> => {
    return apiMutator<RoleMembershipApi>(getRolesRoleMembershipsCreateUrl(organizationId, roleId), {
        ...options,
        method: 'POST',
        headers: { 'Content-Type': 'application/json', ...options?.headers },
        body: JSON.stringify(roleMembershipApi),
    })
}

export const getRolesRoleMembershipsRetrieveUrl = (organizationId: string, roleId: string, id: string) => {
    return `/api/organizations/${organizationId}/roles/${roleId}/role_memberships/${id}/`
}

/**
 * Role endpoints disclose member records, so they scope them the same way the members list
 * does when the org restricts member list visibility.
 */
export const rolesRoleMembershipsRetrieve = async (
    organizationId: string,
    roleId: string,
    id: string,
    options?: RequestInit
): Promise<RoleMembershipApi> => {
    return apiMutator<RoleMembershipApi>(getRolesRoleMembershipsRetrieveUrl(organizationId, roleId, id), {
        ...options,
        method: 'GET',
    })
}

export const getRolesRoleMembershipsDestroyUrl = (organizationId: string, roleId: string, id: string) => {
    return `/api/organizations/${organizationId}/roles/${roleId}/role_memberships/${id}/`
}

/**
 * Role endpoints disclose member records, so they scope them the same way the members list
 * does when the org restricts member list visibility.
 */
export const rolesRoleMembershipsDestroy = async (
    organizationId: string,
    roleId: string,
    id: string,
    options?: RequestInit
): Promise<void> => {
    return apiMutator<void>(getRolesRoleMembershipsDestroyUrl(organizationId, roleId, id), {
        ...options,
        method: 'DELETE',
    })
}

export const getWelcomeCurrentRetrieveUrl = (organizationId: string) => {
    return `/api/organizations/${organizationId}/welcome/current/`
}

/**
 * Aggregated payload for the invited-user welcome screen.
 */
export const welcomeCurrentRetrieve = async (
    organizationId: string,
    options?: RequestInit
): Promise<WelcomeResponseApi> => {
    return apiMutator<WelcomeResponseApi>(getWelcomeCurrentRetrieveUrl(organizationId), {
        ...options,
        method: 'GET',
    })
}

export const getActivityLogListUrl = (projectId: string, params?: ActivityLogListParams) => {
    const normalizedParams = new URLSearchParams()

    Object.entries(params || {}).forEach(([key, value]) => {
        if (value !== undefined) {
            normalizedParams.append(key, value === null ? 'null' : String(value))
        }
    })

    const stringifiedParams = normalizedParams.toString()

    return stringifiedParams.length > 0
        ? `/api/projects/${projectId}/activity_log/?${stringifiedParams}`
        : `/api/projects/${projectId}/activity_log/`
}

export const activityLogList = async (
    projectId: string,
    params?: ActivityLogListParams,
    options?: RequestInit
): Promise<PaginatedActivityLogListApi> => {
    return apiMutator<PaginatedActivityLogListApi>(getActivityLogListUrl(projectId, params), {
        ...options,
        method: 'GET',
    })
}

export const getAdvancedActivityLogsListUrl = (projectId: string, params?: AdvancedActivityLogsListParams) => {
    const normalizedParams = new URLSearchParams()

    Object.entries(params || {}).forEach(([key, value]) => {
        if (value !== undefined) {
            normalizedParams.append(key, value === null ? 'null' : String(value))
        }
    })

    const stringifiedParams = normalizedParams.toString()

    return stringifiedParams.length > 0
        ? `/api/projects/${projectId}/advanced_activity_logs/?${stringifiedParams}`
        : `/api/projects/${projectId}/advanced_activity_logs/`
}

export const advancedActivityLogsList = async (
    projectId: string,
    params?: AdvancedActivityLogsListParams,
    options?: RequestInit
): Promise<PaginatedActivityLogListApi> => {
    return apiMutator<PaginatedActivityLogListApi>(getAdvancedActivityLogsListUrl(projectId, params), {
        ...options,
        method: 'GET',
    })
}

export const getAdvancedActivityLogsAvailableFiltersRetrieveUrl = (projectId: string) => {
    return `/api/projects/${projectId}/advanced_activity_logs/available_filters/`
}

export const advancedActivityLogsAvailableFiltersRetrieve = async (
    projectId: string,
    options?: RequestInit
): Promise<AvailableFiltersResponseApi> => {
    return apiMutator<AvailableFiltersResponseApi>(getAdvancedActivityLogsAvailableFiltersRetrieveUrl(projectId), {
        ...options,
        method: 'GET',
    })
}

export const getAdvancedActivityLogsExportCreateUrl = (projectId: string) => {
    return `/api/projects/${projectId}/advanced_activity_logs/export/`
}

export const advancedActivityLogsExportCreate = async (
    projectId: string,
    activityLogApi: NonReadonly<ActivityLogApi>,
    options?: RequestInit
): Promise<ActivityLogApi> => {
    return apiMutator<ActivityLogApi>(getAdvancedActivityLogsExportCreateUrl(projectId), {
        ...options,
        method: 'POST',
        headers: { 'Content-Type': 'application/json', ...options?.headers },
        body: JSON.stringify(activityLogApi),
    })
}

export const getApprovalPoliciesListUrl = (projectId: string, params?: ApprovalPoliciesListParams) => {
    const normalizedParams = new URLSearchParams()

    Object.entries(params || {}).forEach(([key, value]) => {
        if (value !== undefined) {
            normalizedParams.append(key, value === null ? 'null' : String(value))
        }
    })

    const stringifiedParams = normalizedParams.toString()

    return stringifiedParams.length > 0
        ? `/api/projects/${projectId}/approval_policies/?${stringifiedParams}`
        : `/api/projects/${projectId}/approval_policies/`
}

export const approvalPoliciesList = async (
    projectId: string,
    params?: ApprovalPoliciesListParams,
    options?: RequestInit
): Promise<PaginatedApprovalPolicyListApi> => {
    return apiMutator<PaginatedApprovalPolicyListApi>(getApprovalPoliciesListUrl(projectId, params), {
        ...options,
        method: 'GET',
    })
}

export const getApprovalPoliciesCreateUrl = (projectId: string) => {
    return `/api/projects/${projectId}/approval_policies/`
}

export const approvalPoliciesCreate = async (
    projectId: string,
    approvalPolicyApi: NonReadonly<ApprovalPolicyApi>,
    options?: RequestInit
): Promise<ApprovalPolicyApi> => {
    return apiMutator<ApprovalPolicyApi>(getApprovalPoliciesCreateUrl(projectId), {
        ...options,
        method: 'POST',
        headers: { 'Content-Type': 'application/json', ...options?.headers },
        body: JSON.stringify(approvalPolicyApi),
    })
}

export const getApprovalPoliciesRetrieveUrl = (projectId: string, id: string) => {
    return `/api/projects/${projectId}/approval_policies/${id}/`
}

export const approvalPoliciesRetrieve = async (
    projectId: string,
    id: string,
    options?: RequestInit
): Promise<ApprovalPolicyApi> => {
    return apiMutator<ApprovalPolicyApi>(getApprovalPoliciesRetrieveUrl(projectId, id), {
        ...options,
        method: 'GET',
    })
}

export const getApprovalPoliciesUpdateUrl = (projectId: string, id: string) => {
    return `/api/projects/${projectId}/approval_policies/${id}/`
}

export const approvalPoliciesUpdate = async (
    projectId: string,
    id: string,
    approvalPolicyApi: NonReadonly<ApprovalPolicyApi>,
    options?: RequestInit
): Promise<ApprovalPolicyApi> => {
    return apiMutator<ApprovalPolicyApi>(getApprovalPoliciesUpdateUrl(projectId, id), {
        ...options,
        method: 'PUT',
        headers: { 'Content-Type': 'application/json', ...options?.headers },
        body: JSON.stringify(approvalPolicyApi),
    })
}

export const getApprovalPoliciesPartialUpdateUrl = (projectId: string, id: string) => {
    return `/api/projects/${projectId}/approval_policies/${id}/`
}

export const approvalPoliciesPartialUpdate = async (
    projectId: string,
    id: string,
    patchedApprovalPolicyApi?: NonReadonly<PatchedApprovalPolicyApi>,
    options?: RequestInit
): Promise<ApprovalPolicyApi> => {
    return apiMutator<ApprovalPolicyApi>(getApprovalPoliciesPartialUpdateUrl(projectId, id), {
        ...options,
        method: 'PATCH',
        headers: { 'Content-Type': 'application/json', ...options?.headers },
        body: JSON.stringify(patchedApprovalPolicyApi),
    })
}

export const getApprovalPoliciesDestroyUrl = (projectId: string, id: string) => {
    return `/api/projects/${projectId}/approval_policies/${id}/`
}

export const approvalPoliciesDestroy = async (projectId: string, id: string, options?: RequestInit): Promise<void> => {
    return apiMutator<void>(getApprovalPoliciesDestroyUrl(projectId, id), {
        ...options,
        method: 'DELETE',
    })
}

export const getChangeRequestsListUrl = (projectId: string, params?: ChangeRequestsListParams) => {
    const normalizedParams = new URLSearchParams()

    Object.entries(params || {}).forEach(([key, value]) => {
        if (value !== undefined) {
            normalizedParams.append(key, value === null ? 'null' : String(value))
        }
    })

    const stringifiedParams = normalizedParams.toString()

    return stringifiedParams.length > 0
        ? `/api/projects/${projectId}/change_requests/?${stringifiedParams}`
        : `/api/projects/${projectId}/change_requests/`
}

export const changeRequestsList = async (
    projectId: string,
    params?: ChangeRequestsListParams,
    options?: RequestInit
): Promise<PaginatedChangeRequestListApi> => {
    return apiMutator<PaginatedChangeRequestListApi>(getChangeRequestsListUrl(projectId, params), {
        ...options,
        method: 'GET',
    })
}

export const getChangeRequestsRetrieveUrl = (projectId: string, id: string) => {
    return `/api/projects/${projectId}/change_requests/${id}/`
}

export const changeRequestsRetrieve = async (
    projectId: string,
    id: string,
    options?: RequestInit
): Promise<ChangeRequestApi> => {
    return apiMutator<ChangeRequestApi>(getChangeRequestsRetrieveUrl(projectId, id), {
        ...options,
        method: 'GET',
    })
}

export const getChangeRequestsApproveCreateUrl = (projectId: string, id: string) => {
    return `/api/projects/${projectId}/change_requests/${id}/approve/`
}

/**
 * Approve a change request.
 * If quorum is reached, automatically applies the change immediately.
 */
export const changeRequestsApproveCreate = async (
    projectId: string,
    id: string,
    changeRequestApproveApi?: ChangeRequestApproveApi,
    options?: RequestInit
): Promise<ChangeRequestDecisionResponseApi> => {
    return apiMutator<ChangeRequestDecisionResponseApi>(getChangeRequestsApproveCreateUrl(projectId, id), {
        ...options,
        method: 'POST',
        headers: { 'Content-Type': 'application/json', ...options?.headers },
        body: JSON.stringify(changeRequestApproveApi),
    })
}

export const getChangeRequestsCancelCreateUrl = (projectId: string, id: string) => {
    return `/api/projects/${projectId}/change_requests/${id}/cancel/`
}

/**
 * Cancel a change request.
 * Only the requester can cancel their own pending change request.
 */
export const changeRequestsCancelCreate = async (
    projectId: string,
    id: string,
    changeRequestApi?: NonReadonly<ChangeRequestApi>,
    options?: RequestInit
): Promise<ChangeRequestApi> => {
    return apiMutator<ChangeRequestApi>(getChangeRequestsCancelCreateUrl(projectId, id), {
        ...options,
        method: 'POST',
        headers: { 'Content-Type': 'application/json', ...options?.headers },
        body: JSON.stringify(changeRequestApi),
    })
}

export const getChangeRequestsRejectCreateUrl = (projectId: string, id: string) => {
    return `/api/projects/${projectId}/change_requests/${id}/reject/`
}

/**
 * Reject a change request.
 */
export const changeRequestsRejectCreate = async (
    projectId: string,
    id: string,
    changeRequestRejectApi: ChangeRequestRejectApi,
    options?: RequestInit
): Promise<ChangeRequestDecisionResponseApi> => {
    return apiMutator<ChangeRequestDecisionResponseApi>(getChangeRequestsRejectCreateUrl(projectId, id), {
        ...options,
        method: 'POST',
        headers: { 'Content-Type': 'application/json', ...options?.headers },
        body: JSON.stringify(changeRequestRejectApi),
    })
}

export const getCommentsListUrl = (projectId: string, params?: CommentsListParams) => {
    const normalizedParams = new URLSearchParams()

    Object.entries(params || {}).forEach(([key, value]) => {
        if (value !== undefined) {
            normalizedParams.append(key, value === null ? 'null' : String(value))
        }
    })

    const stringifiedParams = normalizedParams.toString()

    return stringifiedParams.length > 0
        ? `/api/projects/${projectId}/comments/?${stringifiedParams}`
        : `/api/projects/${projectId}/comments/`
}

export const commentsList = async (
    projectId: string,
    params?: CommentsListParams,
    options?: RequestInit
): Promise<PaginatedCommentListApi> => {
    return apiMutator<PaginatedCommentListApi>(getCommentsListUrl(projectId, params), {
        ...options,
        method: 'GET',
    })
}

export const getCommentsCreateUrl = (projectId: string) => {
    return `/api/projects/${projectId}/comments/`
}

/**
 * Create a comment.
 *
 * Support messages are deduplicated: an identical message from the same author on the same
 * ticket within a short window returns the original comment with a 200 instead of creating a
 * second one, and a 409 while a concurrent request is still creating it.
 */
export const commentsCreate = async (
    projectId: string,
    commentApi?: NonReadonly<CommentApi>,
    options?: RequestInit
): Promise<CommentApi> => {
    return apiMutator<CommentApi>(getCommentsCreateUrl(projectId), {
        ...options,
        method: 'POST',
        headers: { 'Content-Type': 'application/json', ...options?.headers },
        body: JSON.stringify(commentApi),
    })
}

export const getCommentsRetrieveUrl = (projectId: string, id: string) => {
    return `/api/projects/${projectId}/comments/${id}/`
}

export const commentsRetrieve = async (projectId: string, id: string, options?: RequestInit): Promise<CommentApi> => {
    return apiMutator<CommentApi>(getCommentsRetrieveUrl(projectId, id), {
        ...options,
        method: 'GET',
    })
}

export const getCommentsUpdateUrl = (projectId: string, id: string) => {
    return `/api/projects/${projectId}/comments/${id}/`
}

export const commentsUpdate = async (
    projectId: string,
    id: string,
    commentApi?: NonReadonly<CommentApi>,
    options?: RequestInit
): Promise<CommentApi> => {
    return apiMutator<CommentApi>(getCommentsUpdateUrl(projectId, id), {
        ...options,
        method: 'PUT',
        headers: { 'Content-Type': 'application/json', ...options?.headers },
        body: JSON.stringify(commentApi),
    })
}

export const getCommentsPartialUpdateUrl = (projectId: string, id: string) => {
    return `/api/projects/${projectId}/comments/${id}/`
}

export const commentsPartialUpdate = async (
    projectId: string,
    id: string,
    patchedCommentApi?: NonReadonly<PatchedCommentApi>,
    options?: RequestInit
): Promise<CommentApi> => {
    return apiMutator<CommentApi>(getCommentsPartialUpdateUrl(projectId, id), {
        ...options,
        method: 'PATCH',
        headers: { 'Content-Type': 'application/json', ...options?.headers },
        body: JSON.stringify(patchedCommentApi),
    })
}

export const getCommentsDestroyUrl = (projectId: string, id: string) => {
    return `/api/projects/${projectId}/comments/${id}/`
}

/**
 * Hard delete of this model is not allowed. Use a patch API call to set "deleted" to true
 */
export const commentsDestroy = async (projectId: string, id: string, options?: RequestInit): Promise<unknown> => {
    return apiMutator<unknown>(getCommentsDestroyUrl(projectId, id), {
        ...options,
        method: 'DELETE',
    })
}

export const getCommentsCompleteCreateUrl = (projectId: string, id: string) => {
    return `/api/projects/${projectId}/comments/${id}/complete/`
}

/**
 * Mark a task-comment as complete. Sets completed_at and completed_by. 400 if the comment is not a task or is already complete.
 */
export const commentsCompleteCreate = async (
    projectId: string,
    id: string,
    options?: RequestInit
): Promise<CommentApi> => {
    return apiMutator<CommentApi>(getCommentsCompleteCreateUrl(projectId, id), {
        ...options,
        method: 'POST',
    })
}

export const getCommentsReopenCreateUrl = (projectId: string, id: string) => {
    return `/api/projects/${projectId}/comments/${id}/reopen/`
}

/**
 * Reopen a completed task-comment. Clears completed_at and completed_by. 400 if the comment is not a task or is already open.
 */
export const commentsReopenCreate = async (
    projectId: string,
    id: string,
    options?: RequestInit
): Promise<CommentApi> => {
    return apiMutator<CommentApi>(getCommentsReopenCreateUrl(projectId, id), {
        ...options,
        method: 'POST',
    })
}

export const getCommentsSendToSlackCreateUrl = (projectId: string, id: string) => {
    return `/api/projects/${projectId}/comments/${id}/send_to_slack/`
}

/**
 * Mirror this discussion thread to a Slack channel. Posts the comment (and its existing replies) as a new Slack thread; later replies on either side sync across. A discussion mirrors to exactly one Slack thread: re-calling with the same channel returns the existing mirror; a different channel is a 400 naming the existing one. 409 while a concurrent send is in flight. 404 when the feature is not enabled for the team. Only the person who started a ticket discussion can send it (403), and it cannot go to a channel shared with another Slack workspace (400). 429 when the Slack integration has made too many channel lookups in the last minute.
 */
export const commentsSendToSlackCreate = async (
    projectId: string,
    id: string,
    sendCommentToSlackApi: SendCommentToSlackApi,
    options?: RequestInit
): Promise<CommentSlackThreadApi> => {
    return apiMutator<CommentSlackThreadApi>(getCommentsSendToSlackCreateUrl(projectId, id), {
        ...options,
        method: 'POST',
        headers: { 'Content-Type': 'application/json', ...options?.headers },
        body: JSON.stringify(sendCommentToSlackApi),
    })
}

export const getCommentsThreadRetrieveUrl = (projectId: string, id: string) => {
    return `/api/projects/${projectId}/comments/${id}/thread/`
}

export const commentsThreadRetrieve = async (projectId: string, id: string, options?: RequestInit): Promise<void> => {
    return apiMutator<void>(getCommentsThreadRetrieveUrl(projectId, id), {
        ...options,
        method: 'GET',
    })
}

export const getCommentsUnlinkSlackThreadCreateUrl = (projectId: string, id: string) => {
    return `/api/projects/${projectId}/comments/${id}/unlink_slack_thread/`
}

/**
 * Undo link_slack_thread on a discussion's opening comment: stop syncing the Slack thread and remove the discussion it created, opening comment and replies. The thread stays in Slack and can be linked again. 400 for a discussion that wasn't linked from an existing thread. 403 for anyone but the person who linked it or an organization admin. 404 when the feature is not enabled for the team.
 */
export const commentsUnlinkSlackThreadCreate = async (
    projectId: string,
    id: string,
    options?: RequestInit
): Promise<void> => {
    return apiMutator<void>(getCommentsUnlinkSlackThreadCreateUrl(projectId, id), {
        ...options,
        method: 'POST',
    })
}

export const getCommentsCountRetrieveUrl = (projectId: string) => {
    return `/api/projects/${projectId}/comments/count/`
}

export const commentsCountRetrieve = async (projectId: string, options?: RequestInit): Promise<void> => {
    return apiMutator<void>(getCommentsCountRetrieveUrl(projectId), {
        ...options,
        method: 'GET',
    })
}

export const getCommentsLinkSlackThreadCreateUrl = (projectId: string) => {
    return `/api/projects/${projectId}/comments/link_slack_thread/`
}

/**
 * Start a discussion from a Slack thread that already exists. The thread's first message becomes the discussion's opening comment, and its replies are imported shortly after. From then on, replies on either side sync across, as for a discussion sent with send_to_slack. A Slack thread can back only one discussion, so linking a thread that already syncs is a 400. 404 when the feature is not enabled for the team.
 */
export const commentsLinkSlackThreadCreate = async (
    projectId: string,
    linkSlackThreadApi: LinkSlackThreadApi,
    options?: RequestInit
): Promise<CommentApi> => {
    return apiMutator<CommentApi>(getCommentsLinkSlackThreadCreateUrl(projectId), {
        ...options,
        method: 'POST',
        headers: { 'Content-Type': 'application/json', ...options?.headers },
        body: JSON.stringify(linkSlackThreadApi),
    })
}

export const getUserFacetSettingsRetrieveUrl = (uuid: string, params: UserFacetSettingsRetrieveParams) => {
    const normalizedParams = new URLSearchParams()

    Object.entries(params || {}).forEach(([key, value]) => {
        if (value !== undefined) {
            normalizedParams.append(key, value === null ? 'null' : String(value))
        }
    })

    const stringifiedParams = normalizedParams.toString()

    return stringifiedParams.length > 0
        ? `/api/user_facet_settings/${uuid}/?${stringifiedParams}`
        : `/api/user_facet_settings/${uuid}/`
}

/**
 * Get the authenticated user's custom facets for a product, within the current team. Pass `@me` as the UUID.
 */
export const userFacetSettingsRetrieve = async (
    uuid: string,
    params: UserFacetSettingsRetrieveParams,
    options?: RequestInit
): Promise<UserFacetSettingsApi> => {
    return apiMutator<UserFacetSettingsApi>(getUserFacetSettingsRetrieveUrl(uuid, params), {
        ...options,
        method: 'GET',
    })
}

export const getUserFacetSettingsPartialUpdateUrl = (uuid: string, params: UserFacetSettingsPartialUpdateParams) => {
    const normalizedParams = new URLSearchParams()

    Object.entries(params || {}).forEach(([key, value]) => {
        if (value !== undefined) {
            normalizedParams.append(key, value === null ? 'null' : String(value))
        }
    })

    const stringifiedParams = normalizedParams.toString()

    return stringifiedParams.length > 0
        ? `/api/user_facet_settings/${uuid}/?${stringifiedParams}`
        : `/api/user_facet_settings/${uuid}/`
}

/**
 * Replace the authenticated user's custom facets for a product, within the current team. Pass `@me` as the UUID.
 */
export const userFacetSettingsPartialUpdate = async (
    uuid: string,
    params: UserFacetSettingsPartialUpdateParams,
    patchedUserFacetSettingsApi?: PatchedUserFacetSettingsApi,
    options?: RequestInit
): Promise<UserFacetSettingsApi> => {
    return apiMutator<UserFacetSettingsApi>(getUserFacetSettingsPartialUpdateUrl(uuid, params), {
        ...options,
        method: 'PATCH',
        headers: { 'Content-Type': 'application/json', ...options?.headers },
        body: JSON.stringify(patchedUserFacetSettingsApi),
    })
}

export const getUserHomeSettingsRetrieveUrl = (uuid: string) => {
    return `/api/user_home_settings/${uuid}/`
}

/**
 * Get the authenticated user's pinned sidebar tabs, configured homepage and Today dashboard for the current team. Pass `@me` as the UUID.
 */
export const userHomeSettingsRetrieve = async (uuid: string, options?: RequestInit): Promise<PinnedSceneTabsApi> => {
    return apiMutator<PinnedSceneTabsApi>(getUserHomeSettingsRetrieveUrl(uuid), {
        ...options,
        method: 'GET',
    })
}

export const getUserHomeSettingsPartialUpdateUrl = (uuid: string) => {
    return `/api/user_home_settings/${uuid}/`
}

/**
 * Update the authenticated user's pinned sidebar tabs, homepage and/or Today dashboard for the current team. Pass `@me` as the UUID. Send `tabs` to replace the pinned tab list, `homepage` to set the home destination (any PostHog URL — dashboard, insight, search results, scene), and `primary_dashboard` to choose the user's own Today dashboard. Any field may be omitted to leave it unchanged; sending `homepage: null` or `{}` clears the homepage.
 */
export const userHomeSettingsPartialUpdate = async (
    uuid: string,
    patchedPinnedSceneTabsApi?: NonReadonly<PatchedPinnedSceneTabsApi>,
    options?: RequestInit
): Promise<PinnedSceneTabsApi> => {
    return apiMutator<PinnedSceneTabsApi>(getUserHomeSettingsPartialUpdateUrl(uuid), {
        ...options,
        method: 'PATCH',
        headers: { 'Content-Type': 'application/json', ...options?.headers },
        body: JSON.stringify(patchedPinnedSceneTabsApi),
    })
}
