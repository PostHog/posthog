import { MakeLogicType, actions, afterMount, connect, kea, listeners, path, reducers, selectors } from 'kea'
import { loaders } from 'kea-loaders'

import { OrganizationMembershipLevel } from 'lib/constants'
import { integrationsLogic } from 'lib/integrations/integrationsLogic'
import { lemonToast } from 'lib/lemon-ui/LemonToast/LemonToast'
import { organizationLogic } from 'scenes/organizationLogic'
import { teamLogic } from 'scenes/teamLogic'

import type { IntegrationType, OrganizationType } from '~/types'

import {
    roleExternalReferencesCreate,
    roleExternalReferencesDestroy,
    roleExternalReferencesList,
    roleExternalReferencesPartialUpdate,
} from 'products/integrations/frontend/generated/api'
import type { RoleExternalReferenceApi, SyncModeEnumApi } from 'products/integrations/frontend/generated/api.schemas'
import { rolesList } from 'products/platform_features/frontend/generated/api'
import type { RoleApi } from 'products/platform_features/frontend/generated/api.schemas'
import {
    signalsCodeownersTeamsList,
    signalsGithubIdentityApplyRoleSyncCreate,
    signalsGithubIdentitySyncCreate,
} from 'products/signals/frontend/generated/api'
import type {
    CodeownersTeamApi,
    CodeownersTeamsResponseApi,
    GitHubIdentitySyncResponseApi,
    RoleSyncActionModeEnumApi,
} from 'products/signals/frontend/generated/api.schemas'

import { captureInboxSettingsChanged } from '../inboxAnalytics'
import { githubMemberMappingsLogic } from './githubMemberMappingsLogic'

const GITHUB_ORG_RE = /^[a-z0-9][a-z0-9-]{0,38}$/
const GITHUB_SLUG_RE = /^[a-z0-9][a-z0-9._-]*$/

export interface ParsedCodeownersTeamInput {
    providerOrganizationId: string
    teamSlug: string
    handle: string
}

export interface CodeownersRoleMappingRow {
    key: string
    providerOrganizationId: string
    teamSlug: string
    handle: string
    repositories: string[]
    explicitReference: RoleExternalReferenceApi | null
    selectedRoleId: string | null
    suggestedRoleId: string | null
    suggestedRoleName: string | null
    suggestedReason: string | null
}

function splitTeamIdentifier(
    withoutAt: string,
    defaultOrganization: string | null
): { org: string; slug: string } | null {
    if (withoutAt.includes('/')) {
        const parts = withoutAt.split('/')
        if (parts.length !== 2) {
            return null
        }
        return { org: parts[0].trim().toLowerCase(), slug: parts[1].trim().toLowerCase() }
    }
    if (!defaultOrganization) {
        return null
    }
    return { org: defaultOrganization.trim().toLowerCase(), slug: withoutAt.toLowerCase() }
}

export function parseCodeownersTeamInput(
    rawInput: string,
    defaultOrganization: string | null
): ParsedCodeownersTeamInput | null {
    const trimmed = rawInput.trim()
    if (!trimmed || trimmed.slice(1).includes('@')) {
        return null
    }
    const withoutAt = trimmed.replace(/^@/, '').trim()
    if (!withoutAt) {
        return null
    }
    const split = splitTeamIdentifier(withoutAt, defaultOrganization)
    if (!split || !GITHUB_ORG_RE.test(split.org) || !GITHUB_SLUG_RE.test(split.slug)) {
        return null
    }
    return {
        providerOrganizationId: split.org,
        teamSlug: split.slug,
        handle: `@${split.org}/${split.slug}`,
    }
}

function formatReferenceHandle(ref: RoleExternalReferenceApi): { org: string; slug: string; handle: string } {
    const org = ref.provider_organization_id.trim().toLowerCase()
    const rawSlug = (ref.provider_role_slug ?? '').trim().toLowerCase()
    if (rawSlug) {
        return { org, slug: rawSlug, handle: `@${org}/${rawSlug}` }
    }
    const cleanedName = ref.provider_role_name.trim()
    if (cleanedName.startsWith('@')) {
        const slugPart = cleanedName.split('/')[1]?.trim().toLowerCase() || ref.provider_role_id.trim().toLowerCase()
        return { org, slug: slugPart, handle: cleanedName.toLowerCase() }
    }
    const fallbackSlug =
        cleanedName
            .toLowerCase()
            .replace(/[^a-z0-9._-]+/g, '-')
            .replace(/^-+|-+$/g, '') || ref.provider_role_id.trim().toLowerCase()
    return { org, slug: fallbackSlug, handle: `@${org}/${fallbackSlug}` }
}

function partitionReferences(references: readonly RoleExternalReferenceApi[]): {
    activeRefByKey: Map<string, RoleExternalReferenceApi>
    orphanedRefs: RoleExternalReferenceApi[]
} {
    const activeRefByKey = new Map<string, RoleExternalReferenceApi>()
    const orphanedRefs: RoleExternalReferenceApi[] = []

    for (const ref of references) {
        if (ref.orphaned_at !== null) {
            orphanedRefs.push(ref)
            continue
        }
        const slug = (ref.provider_role_slug || ref.provider_role_id).trim().toLowerCase()
        if (slug) {
            activeRefByKey.set(`${ref.provider_organization_id.trim().toLowerCase()}/${slug}`, ref)
        }
    }
    return { activeRefByKey, orphanedRefs }
}

function buildRowFromReference(key: string, ref: RoleExternalReferenceApi): CodeownersRoleMappingRow {
    const formatted = formatReferenceHandle(ref)
    return {
        key,
        providerOrganizationId: formatted.org,
        teamSlug: formatted.slug,
        handle: formatted.handle,
        repositories: [],
        explicitReference: ref,
        selectedRoleId: ref.role,
        suggestedRoleId: null,
        suggestedRoleName: null,
        suggestedReason: null,
    }
}

function compareMappingRows(a: CodeownersRoleMappingRow, b: CodeownersRoleMappingRow): number {
    const aOrphaned = a.explicitReference?.orphaned_at != null ? 1 : 0
    const bOrphaned = b.explicitReference?.orphaned_at != null ? 1 : 0
    if (aOrphaned !== bOrphaned) {
        return aOrphaned - bOrphaned
    }
    return a.handle.localeCompare(b.handle)
}

function buildRowFromScannedTeam(
    scanned: CodeownersTeamApi,
    activeRefByKey: Map<string, RoleExternalReferenceApi>
): CodeownersRoleMappingRow {
    const org = scanned.provider_organization_id.toLowerCase()
    const slug = scanned.team_slug.toLowerCase()
    const key = `${org}/${slug}`
    const explicitReference = activeRefByKey.get(key) ?? null
    const hasProposalOnly = explicitReference === null && scanned.match_status === 'proposed'
    return {
        key,
        providerOrganizationId: org,
        teamSlug: slug,
        handle: `@${org}/${slug}`,
        repositories: [...scanned.repositories],
        explicitReference,
        selectedRoleId: explicitReference?.role ?? null,
        suggestedRoleId: hasProposalOnly ? scanned.likely_role_id : null,
        suggestedRoleName: hasProposalOnly ? scanned.likely_role_name : null,
        suggestedReason: hasProposalOnly ? scanned.match_reason : null,
    }
}

export function mergeCodeownersMappingRows(
    scannedTeams: readonly CodeownersTeamApi[],
    references: readonly RoleExternalReferenceApi[]
): CodeownersRoleMappingRow[] {
    const { activeRefByKey, orphanedRefs } = partitionReferences(references)
    const rowsByKey = new Map<string, CodeownersRoleMappingRow>()

    for (const scanned of scannedTeams) {
        const row = buildRowFromScannedTeam(scanned, activeRefByKey)
        rowsByKey.set(row.key, row)
    }

    for (const [key, ref] of activeRefByKey.entries()) {
        if (!rowsByKey.has(key)) {
            rowsByKey.set(key, buildRowFromReference(key, ref))
        }
    }

    for (const ref of orphanedRefs) {
        const key = `orphaned:${ref.id}`
        rowsByKey.set(key, buildRowFromReference(key, ref))
    }

    return Array.from(rowsByKey.values()).sort(compareMappingRows)
}

function mergeScanResponses(
    previous: CodeownersTeamsResponseApi | null,
    incoming: CodeownersTeamsResponseApi
): CodeownersTeamsResponseApi {
    if (!previous) {
        return incoming
    }
    const byKey = new Map<string, CodeownersTeamApi>()
    for (const team of previous.teams) {
        byKey.set(`${team.provider_organization_id}/${team.team_slug}`, team)
    }
    for (const team of incoming.teams) {
        const key = `${team.provider_organization_id}/${team.team_slug}`
        const existing = byKey.get(key)
        const mergedRepos = existing
            ? Array.from(new Set([...existing.repositories, ...team.repositories]))
            : [...team.repositories]
        byKey.set(key, {
            ...team,
            repositories: mergedRepos,
        })
    }
    return {
        teams: Array.from(byKey.values()).sort((a, b) => a.handle.localeCompare(b.handle)),
        scanned_repository_count: Math.max(previous.scanned_repository_count, incoming.scanned_repository_count),
        total_repository_count: Math.max(previous.total_repository_count, incoming.total_repository_count),
    }
}

function upsertReferenceInList(
    currentRefs: RoleExternalReferenceApi[],
    updated: RoleExternalReferenceApi
): RoleExternalReferenceApi[] {
    const exists = currentRefs.some((item) => item.id === updated.id)
    if (exists) {
        return currentRefs.map((item) => (item.id === updated.id ? updated : item))
    }
    return [...currentRefs, updated]
}

function toastForSyncMode(mode: RoleSyncActionModeEnumApi, handle: string): string {
    if (mode === 'auto') {
        return `Keeping ${handle} in sync`
    }
    if (mode === 'once') {
        return `Synced members for ${handle}`
    }
    return `Paused automatic sync for ${handle}`
}

// Generated by kea-typegen. Update if you're an agent, ignore if you're human.
export interface codeownersRoleMappingsLogicValues {
    githubIntegrations: IntegrationType[] // integrationsLogic
    currentOrganization: OrganizationType | null // organizationLogic
    currentOrganizationId: string // organizationLogic
    currentTeamId: number | null // teamLogic
    addMappingDisabledReason: string | null
    addingMapping: boolean
    canManageMappings: boolean
    defaultGithubOrganization: string | null
    draftRoleId: string | null
    draftTeamHandle: string
    initialLoading: boolean
    loadError: boolean
    parsedDraftTeam: ParsedCodeownersTeamInput | null
    references: RoleExternalReferenceApi[] | null
    referencesLoading: boolean
    roles: RoleApi[] | null
    rolesLoading: boolean
    rows: CodeownersRoleMappingRow[]
    savingTeamKeys: Record<string, boolean>
    scanIntegrationId: number | null
    scanRepository: string
    scanResult: CodeownersTeamsResponseApi | null
    scanResultLoading: boolean
    syncOutcome: GitHubIdentitySyncResponseApi | null
    syncOutcomeLoading: boolean
}

// Generated by kea-typegen. Update if you're an agent, ignore if you're human.
export interface codeownersRoleMappingsLogicActions {
    addManualMapping: () => {
        value: true
    }
    addManualMappingFinished: (
        references: RoleExternalReferenceApi[] | null,
        succeeded: boolean
    ) => {
        references: RoleExternalReferenceApi[] | null
        succeeded: boolean
    }
    applyReferenceSync: (
        row: CodeownersRoleMappingRow,
        mode: RoleSyncActionModeEnumApi
    ) => {
        mode: RoleSyncActionModeEnumApi
        row: CodeownersRoleMappingRow
    }
    applyReferenceSyncFinished: (
        key: string,
        updated: RoleExternalReferenceApi | null
    ) => {
        key: string
        updated: RoleExternalReferenceApi | null
    }
    loadCodeownersTeams: () => any
    loadCodeownersTeamsFailure: (
        error: string,
        errorObject?: any
    ) => {
        error: string
        errorObject?: any
    }
    loadCodeownersTeamsSuccess: (
        scanResult: CodeownersTeamsResponseApi,
        payload?: any
    ) => {
        scanResult: CodeownersTeamsResponseApi
        payload?: any
    }
    loadReferences: () => any
    loadReferencesFailure: (
        error: string,
        errorObject?: any
    ) => {
        error: string
        errorObject?: any
    }
    loadReferencesSuccess: (
        references: RoleExternalReferenceApi[],
        payload?: any
    ) => {
        references: RoleExternalReferenceApi[]
        payload?: any
    }
    loadRoles: () => any
    loadRolesFailure: (
        error: string,
        errorObject?: any
    ) => {
        error: string
        errorObject?: any
    }
    loadRolesSuccess: (
        roles: RoleApi[],
        payload?: any
    ) => {
        roles: RoleApi[]
        payload?: any
    }
    reloadAll: () => {
        value: true
    }
    rescanCodeownersTeams: () => any
    rescanCodeownersTeamsFailure: (
        error: string,
        errorObject?: any
    ) => {
        error: string
        errorObject?: any
    }
    rescanCodeownersTeamsSuccess: (
        scanResult: CodeownersTeamsResponseApi,
        payload?: any
    ) => {
        scanResult: CodeownersTeamsResponseApi
        payload?: any
    }
    scanSingleRepository: ({ repository }: { repository: string }) => {
        repository: string
    }
    scanSingleRepositoryFailure: (
        error: string,
        errorObject?: any
    ) => {
        error: string
        errorObject?: any
    }
    scanSingleRepositorySuccess: (
        scanResult: CodeownersTeamsResponseApi | null,
        payload?: {
            repository: string
        }
    ) => {
        scanResult: CodeownersTeamsResponseApi | null
        payload?: {
            repository: string
        }
    }
    setDraftRoleId: (roleId: string | null) => {
        roleId: string | null
    }
    setDraftTeamHandle: (teamHandle: string) => {
        teamHandle: string
    }
    setScanIntegrationId: (integrationId: number | null) => {
        integrationId: number | null
    }
    setScanRepository: (repository: string) => {
        repository: string
    }
    setTeamRole: (
        row: CodeownersRoleMappingRow,
        roleId: string | null
    ) => {
        roleId: string | null
        row: CodeownersRoleMappingRow
    }
    setTeamRoleFinished: (
        key: string,
        references: RoleExternalReferenceApi[] | null
    ) => {
        key: string
        references: RoleExternalReferenceApi[] | null
    }
    syncGithubTeams: () => any
    syncGithubTeamsFailure: (
        error: string,
        errorObject?: any
    ) => {
        error: string
        errorObject?: any
    }
    syncGithubTeamsSuccess: (
        syncOutcome: GitHubIdentitySyncResponseApi | null,
        payload?: any
    ) => {
        syncOutcome: GitHubIdentitySyncResponseApi | null
        payload?: any
    }
}

// Generated by kea-typegen. Update if you're an agent, ignore if you're human.
export interface codeownersRoleMappingsLogicMeta {
    __keaTypeGenInternalSelectorTypes: {
        canManageMappings: (currentOrganization: OrganizationType | null) => boolean
        defaultGithubOrganization: (githubIntegrations: IntegrationType[]) => string | null
        initialLoading: (
            roles: RoleApi[] | null,
            references: RoleExternalReferenceApi[] | null,
            rolesLoading: boolean,
            referencesLoading: boolean,
            scanResult: CodeownersTeamsResponseApi | null,
            scanResultLoading: boolean
        ) => boolean
        rows: (
            scanResult: CodeownersTeamsResponseApi | null,
            references: RoleExternalReferenceApi[] | null
        ) => CodeownersRoleMappingRow[]
        parsedDraftTeam: (
            draftTeamHandle: string,
            defaultGithubOrganization: string | null
        ) => ParsedCodeownersTeamInput | null
        addMappingDisabledReason: (
            canManageMappings: boolean,
            roles: RoleApi[] | null,
            draftTeamHandle: string,
            parsedDraftTeam: ParsedCodeownersTeamInput | null,
            draftRoleId: string | null
        ) => string | null
    }
}

export type codeownersRoleMappingsLogicType = MakeLogicType<
    codeownersRoleMappingsLogicValues,
    codeownersRoleMappingsLogicActions,
    Record<string, any>,
    codeownersRoleMappingsLogicMeta
>

export const codeownersRoleMappingsLogic = kea<codeownersRoleMappingsLogicType>([
    path(['products', 'signals', 'frontend', 'inbox', 'logics', 'codeownersRoleMappingsLogic']),
    connect(() => ({
        values: [
            teamLogic,
            ['currentTeamId'],
            organizationLogic,
            ['currentOrganization', 'currentOrganizationId'],
            integrationsLogic,
            ['githubIntegrations'],
        ],
    })),
    actions({
        reloadAll: true,
        setDraftTeamHandle: (teamHandle: string) => ({ teamHandle }),
        setDraftRoleId: (roleId: string | null) => ({ roleId }),
        setScanIntegrationId: (integrationId: number | null) => ({ integrationId }),
        setScanRepository: (repository: string) => ({ repository }),
        setTeamRole: (row: CodeownersRoleMappingRow, roleId: string | null) => ({ row, roleId }),
        setTeamRoleFinished: (key: string, references: RoleExternalReferenceApi[] | null) => ({ key, references }),
        applyReferenceSync: (row: CodeownersRoleMappingRow, mode: RoleSyncActionModeEnumApi) => ({ row, mode }),
        applyReferenceSyncFinished: (key: string, updated: RoleExternalReferenceApi | null) => ({ key, updated }),
        addManualMapping: true,
        addManualMappingFinished: (references: RoleExternalReferenceApi[] | null, succeeded: boolean) => ({
            references,
            succeeded,
        }),
    }),
    loaders(({ values }) => ({
        roles: [
            null as RoleApi[] | null,
            {
                loadRoles: async () => {
                    if (!values.currentOrganizationId) {
                        return []
                    }
                    const response = await rolesList(values.currentOrganizationId)
                    return response.results
                },
            },
        ],
        references: [
            null as RoleExternalReferenceApi[] | null,
            {
                loadReferences: async () => {
                    if (!values.currentOrganizationId) {
                        return []
                    }
                    const response = await roleExternalReferencesList(values.currentOrganizationId, {
                        provider: 'github',
                    })
                    return response.results
                },
            },
        ],
        scanResult: [
            null as CodeownersTeamsResponseApi | null,
            {
                loadCodeownersTeams: async () => {
                    if (values.currentTeamId == null) {
                        return { teams: [], scanned_repository_count: 0, total_repository_count: 0 }
                    }
                    return await signalsCodeownersTeamsList(String(values.currentTeamId))
                },
                rescanCodeownersTeams: async () => {
                    if (values.currentTeamId == null) {
                        return { teams: [], scanned_repository_count: 0, total_repository_count: 0 }
                    }
                    return await signalsCodeownersTeamsList(String(values.currentTeamId))
                },
                scanSingleRepository: async ({ repository }: { repository: string }) => {
                    if (values.currentTeamId == null || !repository) {
                        return values.scanResult
                    }
                    const response = await signalsCodeownersTeamsList(String(values.currentTeamId), { repository })
                    return mergeScanResponses(values.scanResult, response)
                },
            },
        ],
        syncOutcome: [
            null as GitHubIdentitySyncResponseApi | null,
            {
                syncGithubTeams: async () => {
                    if (values.currentTeamId == null) {
                        return null
                    }
                    return await signalsGithubIdentitySyncCreate(String(values.currentTeamId))
                },
            },
        ],
    })),
    reducers({
        references: {
            setTeamRoleFinished: (state, { references }) => references ?? state,
            addManualMappingFinished: (state, { references }) => references ?? state,
            applyReferenceSyncFinished: (state, { updated }) =>
                updated && state ? state.map((item) => (item.id === updated.id ? updated : item)) : state,
        },
        loadError: [
            false,
            {
                loadRoles: () => false,
                loadReferences: () => false,
                loadRolesFailure: () => true,
                loadReferencesFailure: () => true,
            },
        ],
        savingTeamKeys: [
            {} as Record<string, boolean>,
            {
                setTeamRole: (state, { row }) => ({ ...state, [row.key]: true }),
                setTeamRoleFinished: (state, { key }) => {
                    const next = { ...state }
                    delete next[key]
                    return next
                },
                applyReferenceSync: (state, { row }) => ({ ...state, [row.key]: true }),
                applyReferenceSyncFinished: (state, { key }) => {
                    const next = { ...state }
                    delete next[key]
                    return next
                },
            },
        ],
        addingMapping: [
            false,
            {
                addManualMapping: () => true,
                addManualMappingFinished: () => false,
            },
        ],
        draftTeamHandle: [
            '',
            {
                setDraftTeamHandle: (_, { teamHandle }) => teamHandle,
                addManualMappingFinished: (state, { succeeded }) => (succeeded ? '' : state),
            },
        ],
        draftRoleId: [
            null as string | null,
            {
                setDraftRoleId: (_, { roleId }) => roleId,
                addManualMappingFinished: (state, { succeeded }) => (succeeded ? null : state),
            },
        ],
        scanIntegrationId: [
            null as number | null,
            {
                setScanIntegrationId: (_, { integrationId }) => integrationId,
            },
        ],
        scanRepository: [
            '',
            {
                setScanRepository: (_, { repository }) => repository,
                setScanIntegrationId: () => '',
                scanSingleRepositorySuccess: () => '',
            },
        ],
    }),
    selectors({
        canManageMappings: [
            (s) => [s.currentOrganization],
            (currentOrganization: OrganizationType | null): boolean =>
                Boolean(
                    currentOrganization &&
                    (currentOrganization.membership_level ?? 0) >= OrganizationMembershipLevel.Admin
                ),
        ],
        defaultGithubOrganization: [
            (s) => [s.githubIntegrations],
            (githubIntegrations: IntegrationType[]): string | null =>
                githubIntegrations.length === 1 ? githubIntegrations[0].display_name : null,
        ],
        initialLoading: [
            (s) => [s.roles, s.references, s.rolesLoading, s.referencesLoading, s.scanResult, s.scanResultLoading],
            (
                roles: RoleApi[] | null,
                references: RoleExternalReferenceApi[] | null,
                rolesLoading: boolean,
                referencesLoading: boolean,
                scanResult: CodeownersTeamsResponseApi | null,
                scanResultLoading: boolean
            ): boolean =>
                (roles === null && rolesLoading) ||
                (references === null && referencesLoading) ||
                (scanResult === null && scanResultLoading),
        ],
        rows: [
            (s) => [s.scanResult, s.references],
            (
                scanResult: CodeownersTeamsResponseApi | null,
                references: RoleExternalReferenceApi[] | null
            ): CodeownersRoleMappingRow[] => mergeCodeownersMappingRows(scanResult?.teams ?? [], references ?? []),
        ],
        parsedDraftTeam: [
            (s) => [s.draftTeamHandle, s.defaultGithubOrganization],
            (draftTeamHandle: string, defaultGithubOrganization: string | null): ParsedCodeownersTeamInput | null =>
                parseCodeownersTeamInput(draftTeamHandle, defaultGithubOrganization),
        ],
        addMappingDisabledReason: [
            (s) => [s.canManageMappings, s.roles, s.draftTeamHandle, s.parsedDraftTeam, s.draftRoleId],
            (
                canManageMappings: boolean,
                roles: RoleApi[] | null,
                draftTeamHandle: string,
                parsedDraftTeam: ParsedCodeownersTeamInput | null,
                draftRoleId: string | null
            ): string | null => {
                if (!canManageMappings) {
                    return 'Only organization admins can change role mappings'
                }
                if ((roles?.length ?? 0) === 0) {
                    return 'Create a PostHog role in organization settings first'
                }
                if (!draftTeamHandle.trim()) {
                    return 'Enter a GitHub team like @org/team-slug'
                }
                if (!parsedDraftTeam) {
                    return 'Use the @organization/team-slug format'
                }
                return draftRoleId ? null : 'Pick a PostHog role'
            },
        ],
    }),
    listeners(({ actions, values }) => ({
        reloadAll: () => {
            actions.loadRoles()
            actions.loadReferences()
            actions.loadCodeownersTeams()
            githubMemberMappingsLogic.findMounted()?.actions.loadMappings()
        },
        syncGithubTeamsSuccess: ({ syncOutcome }) => {
            actions.reloadAll()
            if (!syncOutcome) {
                return
            }
            if (syncOutcome.skipped_missing_members_permission) {
                lemonToast.warning('GitHub organization Members: Read permission is required to sync teams')
            } else {
                lemonToast.success('Synced GitHub teams and member mappings')
            }
            captureInboxSettingsChanged({
                setting: 'github_roles_synced',
                newValue: syncOutcome.created_roles + syncOutcome.updated_roles + syncOutcome.proposed_roles,
                success: !syncOutcome.skipped_missing_members_permission,
                scope: 'team',
            })
        },
        syncGithubTeamsFailure: () => {
            captureInboxSettingsChanged({
                setting: 'github_roles_synced',
                newValue: null,
                success: false,
                scope: 'team',
            })
        },
        rescanCodeownersTeamsSuccess: ({ scanResult }) => {
            if (scanResult) {
                captureInboxSettingsChanged({
                    setting: 'codeowners_teams_scanned',
                    newValue: scanResult.teams.length,
                    success: true,
                    scope: 'team',
                })
            }
        },
        rescanCodeownersTeamsFailure: () => {
            captureInboxSettingsChanged({
                setting: 'codeowners_teams_scanned',
                newValue: null,
                success: false,
                scope: 'team',
            })
        },
        scanSingleRepositorySuccess: ({ scanResult }) => {
            if (scanResult) {
                captureInboxSettingsChanged({
                    setting: 'codeowners_teams_scanned',
                    newValue: scanResult.teams.length,
                    success: true,
                    scope: 'team',
                })
            }
        },
        scanSingleRepositoryFailure: () => {
            captureInboxSettingsChanged({
                setting: 'codeowners_teams_scanned',
                newValue: null,
                success: false,
                scope: 'team',
            })
        },
        applyReferenceSync: async ({ row, mode }) => {
            if (values.currentTeamId == null || !row.explicitReference) {
                actions.applyReferenceSyncFinished(row.key, null)
                return
            }
            try {
                const applied = await signalsGithubIdentityApplyRoleSyncCreate(String(values.currentTeamId), {
                    reference_id: row.explicitReference.id,
                    mode,
                })
                const updated: RoleExternalReferenceApi = {
                    ...row.explicitReference,
                    sync_mode: applied.sync_mode as SyncModeEnumApi,
                    match_reason: applied.match_reason,
                    orphaned_at: applied.orphaned_at,
                    last_synced_at: applied.last_synced_at,
                }
                actions.applyReferenceSyncFinished(row.key, updated)
                actions.loadRoles()
                lemonToast.success(toastForSyncMode(mode, row.handle))
                captureInboxSettingsChanged({
                    setting: 'github_role_sync_mode_updated',
                    newValue: mode,
                    success: true,
                    scope: 'team',
                })
            } catch (error) {
                actions.applyReferenceSyncFinished(row.key, null)
                const detail = (error as { detail?: string })?.detail
                lemonToast.error(detail || "Couldn't update role sync")
                captureInboxSettingsChanged({
                    setting: 'github_role_sync_mode_updated',
                    newValue: mode,
                    success: false,
                    scope: 'team',
                })
            }
        },
        setTeamRole: async ({ row, roleId }) => {
            if (!values.currentOrganizationId) {
                actions.setTeamRoleFinished(row.key, null)
                return
            }
            const currentRefs = values.references ?? []
            try {
                if (roleId === null) {
                    if (!row.explicitReference) {
                        actions.setTeamRoleFinished(row.key, currentRefs)
                        return
                    }
                    await roleExternalReferencesDestroy(values.currentOrganizationId, row.explicitReference.id)
                    const nextRefs = currentRefs.filter((item) => item.id !== row.explicitReference?.id)
                    actions.setTeamRoleFinished(row.key, nextRefs)
                    captureInboxSettingsChanged({
                        setting: 'codeowners_role_mapping_removed',
                        newValue: null,
                        success: true,
                        scope: 'team',
                    })
                    actions.loadCodeownersTeams()
                    return
                }

                const updated = row.explicitReference
                    ? await roleExternalReferencesPartialUpdate(
                          values.currentOrganizationId,
                          row.explicitReference.id,
                          { role: roleId }
                      )
                    : await roleExternalReferencesCreate(values.currentOrganizationId, {
                          provider: 'github',
                          provider_organization_id: row.providerOrganizationId,
                          provider_role_id: row.teamSlug,
                          provider_role_slug: row.teamSlug,
                          provider_role_name: row.handle,
                          role: roleId,
                      })
                actions.setTeamRoleFinished(row.key, upsertReferenceInList(currentRefs, updated))
                captureInboxSettingsChanged({
                    setting: 'codeowners_role_mapping_saved',
                    newValue: roleId,
                    success: true,
                    scope: 'team',
                })
                actions.loadCodeownersTeams()
            } catch {
                actions.setTeamRoleFinished(row.key, null)
                lemonToast.error("Couldn't save role mapping")
                captureInboxSettingsChanged({
                    setting: roleId === null ? 'codeowners_role_mapping_removed' : 'codeowners_role_mapping_saved',
                    newValue: roleId,
                    success: false,
                    scope: 'team',
                })
            }
        },
        addManualMapping: async () => {
            const parsed = values.parsedDraftTeam
            const roleId = values.draftRoleId
            if (!values.currentOrganizationId || !parsed || !roleId) {
                actions.addManualMappingFinished(null, false)
                return
            }
            const currentRefs = values.references ?? []
            const existing = currentRefs.find(
                (ref) =>
                    ref.orphaned_at === null &&
                    ref.provider_organization_id.toLowerCase() === parsed.providerOrganizationId &&
                    (ref.provider_role_slug ?? ref.provider_role_id).toLowerCase() === parsed.teamSlug
            )
            try {
                const updated = existing
                    ? await roleExternalReferencesPartialUpdate(values.currentOrganizationId, existing.id, {
                          role: roleId,
                      })
                    : await roleExternalReferencesCreate(values.currentOrganizationId, {
                          provider: 'github',
                          provider_organization_id: parsed.providerOrganizationId,
                          provider_role_id: parsed.teamSlug,
                          provider_role_slug: parsed.teamSlug,
                          provider_role_name: parsed.handle,
                          role: roleId,
                      })
                actions.addManualMappingFinished(upsertReferenceInList(currentRefs, updated), true)
                captureInboxSettingsChanged({
                    setting: 'codeowners_role_mapping_saved',
                    newValue: roleId,
                    success: true,
                    scope: 'team',
                })
                actions.loadCodeownersTeams()
            } catch {
                actions.addManualMappingFinished(null, false)
                lemonToast.error("Couldn't add role mapping")
                captureInboxSettingsChanged({
                    setting: 'codeowners_role_mapping_saved',
                    newValue: roleId,
                    success: false,
                    scope: 'team',
                })
            }
        },
    })),
    afterMount(({ actions }) => {
        actions.reloadAll()
    }),
])
