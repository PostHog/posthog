import { useActions, useValues } from 'kea'

import { IconPlus, IconRefresh, IconX } from '@posthog/icons'
import {
    LemonBanner,
    LemonButton,
    LemonInput,
    LemonSelect,
    LemonSkeleton,
    LemonTag,
    Link,
    Tooltip,
} from '@posthog/lemon-ui'

import { integrationsLogic } from 'lib/integrations/integrationsLogic'
import { PaginationControl, usePagination } from 'lib/lemon-ui/PaginationControl'
import { urls } from 'scenes/urls'

import { GitHubRoleMappingRow, githubRoleMappingsLogic } from '../../logics/githubRoleMappingsLogic'

const MAPPINGS_PAGE_SIZE = 10

function buildProposedSyncTooltip(matchReason: string | null | undefined): string {
    const base =
        'Pre-existing PostHog role whose GitHub roster has not been applied yet. Choose Sync once to update members now, or Keep in sync to follow future GitHub team changes.'
    const trimmed = matchReason?.trim()
    return trimmed ? `${trimmed} ${base}` : base
}

function ProposedSyncActions({
    row,
    disabledReason,
}: {
    row: GitHubRoleMappingRow
    disabledReason: string | undefined
}): JSX.Element {
    const { applyReferenceSync } = useActions(githubRoleMappingsLogic)
    return (
        <div className="flex flex-wrap items-center gap-1">
            <Tooltip title={buildProposedSyncTooltip(row.reference.match_reason)}>
                <LemonTag size="small" type="highlight">
                    Proposed
                </LemonTag>
            </Tooltip>
            <LemonButton
                size="xsmall"
                type="secondary"
                disabledReason={disabledReason}
                onClick={() => applyReferenceSync(row, 'once')}
                data-attr="signals-github-role-sync-once"
            >
                Sync once
            </LemonButton>
            <LemonButton
                size="xsmall"
                type="secondary"
                disabledReason={disabledReason}
                onClick={() => applyReferenceSync(row, 'auto')}
                data-attr="signals-github-role-keep-in-sync"
            >
                Keep in sync
            </LemonButton>
        </div>
    )
}

function RowSyncStatus({
    row,
    saving,
    canManageMappings,
}: {
    row: GitHubRoleMappingRow
    saving: boolean
    canManageMappings: boolean
}): JSX.Element | null {
    const { applyReferenceSync } = useActions(githubRoleMappingsLogic)
    const ref = row.reference
    const actionDisabledReason = !canManageMappings
        ? 'Only organization admins can change role sync'
        : saving
          ? 'Updating role sync'
          : undefined

    if (ref.orphaned_at !== null) {
        return (
            <Tooltip title="This team was deleted on GitHub. Its PostHog role and members were preserved.">
                <LemonTag size="small" type="warning">
                    Orphaned
                </LemonTag>
            </Tooltip>
        )
    }
    if (ref.sync_mode === 'auto') {
        return (
            <Tooltip title="Automatically synced with GitHub.">
                <LemonTag size="small" type="success">
                    Synced
                </LemonTag>
            </Tooltip>
        )
    }
    if (ref.sync_mode === 'proposed') {
        return <ProposedSyncActions row={row} disabledReason={actionDisabledReason} />
    }
    if (ref.last_synced_at !== null) {
        return (
            <LemonButton
                size="xsmall"
                type="tertiary"
                disabledReason={actionDisabledReason}
                onClick={() => applyReferenceSync(row, 'auto')}
                data-attr="signals-github-role-keep-in-sync"
            >
                Keep in sync
            </LemonButton>
        )
    }
    return null
}

function getRowTooltip(row: GitHubRoleMappingRow): string {
    if (row.reference.orphaned_at != null) {
        return 'Deleted on GitHub (PostHog role preserved)'
    }
    if (row.reference.last_synced_at != null) {
        return `Synced from GitHub (${row.reference.provider_role_name})`
    }
    return 'Mapped manually'
}

function getMappingDisabledReason(canManage: boolean, saving: boolean, hasRoles = true): string | undefined {
    if (!canManage) {
        return 'Only organization admins can change role mappings'
    }
    if (saving) {
        return 'Saving mapping'
    }
    if (!hasRoles) {
        return 'Create a PostHog role in organization settings first'
    }
    return undefined
}

function MappingRow({ row }: { row: GitHubRoleMappingRow }): JSX.Element {
    const { roles, canManageMappings, savingReferenceIds } = useValues(githubRoleMappingsLogic)
    const { setTeamRole } = useActions(githubRoleMappingsLogic)

    const saving = Boolean(savingReferenceIds[row.key])
    const roleOptions = (roles ?? []).map((role) => ({
        value: role.id,
        label: role.name,
    }))

    return (
        <div className="flex flex-wrap items-center gap-2 py-0.5">
            <Tooltip title={getRowTooltip(row)}>
                <span className="min-w-36 flex-1 truncate font-mono text-xs text-default" translate="no">
                    {row.handle}
                </span>
            </Tooltip>
            <RowSyncStatus row={row} saving={saving} canManageMappings={canManageMappings} />
            <LemonSelect
                size="small"
                className="w-48"
                value={row.reference.role}
                options={roleOptions}
                placeholder="Select PostHog role"
                disabledReason={getMappingDisabledReason(canManageMappings, saving, roleOptions.length > 0)}
                loading={saving}
                onChange={(roleId) => setTeamRole(row, roleId)}
                data-attr="signals-github-role-mapping-select"
            />
            <div className="flex w-6 shrink-0 justify-end">
                <Tooltip title="Unlink GitHub team mapping (keeps PostHog role)">
                    <LemonButton
                        size="xsmall"
                        icon={<IconX />}
                        aria-label={`Remove mapping for ${row.handle}`}
                        disabledReason={getMappingDisabledReason(canManageMappings, saving)}
                        onClick={() => setTeamRole(row, null)}
                        data-attr="signals-github-role-mapping-clear"
                    />
                </Tooltip>
            </div>
        </div>
    )
}

function AddMappingRow(): JSX.Element {
    const {
        roles,
        draftTeamHandle,
        draftRoleId,
        addingMapping,
        addMappingDisabledReason,
        canManageMappings,
        defaultGithubOrganization,
    } = useValues(githubRoleMappingsLogic)
    const { setDraftTeamHandle, setDraftRoleId, addManualMapping } = useActions(githubRoleMappingsLogic)

    const roleOptions = (roles ?? []).map((role) => ({
        value: role.id,
        label: role.name,
    }))
    const placeholder = defaultGithubOrganization
        ? `@${defaultGithubOrganization.toLowerCase()}/team-slug`
        : '@organization/team-slug'

    return (
        <div className="flex flex-wrap items-center gap-1 pt-1">
            <LemonInput
                size="small"
                className="min-w-44 flex-1"
                placeholder={placeholder}
                value={draftTeamHandle}
                disabledReason={getMappingDisabledReason(canManageMappings, addingMapping)}
                onChange={setDraftTeamHandle}
            />
            <LemonSelect
                size="small"
                className="w-48"
                value={draftRoleId}
                options={roleOptions}
                placeholder="PostHog role"
                disabledReason={getMappingDisabledReason(canManageMappings, addingMapping, roleOptions.length > 0)}
                onChange={(roleId) => setDraftRoleId(roleId)}
            />
            <LemonButton
                size="small"
                type="secondary"
                icon={<IconPlus />}
                loading={addingMapping}
                disabledReason={addMappingDisabledReason ?? undefined}
                onClick={addManualMapping}
                data-attr="signals-github-role-mapping-add"
            >
                Add
            </LemonButton>
        </div>
    )
}

export function GitHubRoleMappings(): JSX.Element {
    const { githubIntegrations } = useValues(integrationsLogic)
    const {
        roles,
        rows,
        initialLoading,
        loadError,
        syncOutcome,
        syncOutcomeLoading,
        backgroundSyncActive,
        canManageMappings,
    } = useValues(githubRoleMappingsLogic)
    const { reloadAll, syncGithubTeams } = useActions(githubRoleMappingsLogic)
    const pagination = usePagination(rows, { pageSize: MAPPINGS_PAGE_SIZE, useUrl: false })
    const hasGitHub = githubIntegrations.length > 0

    return (
        <div className="flex flex-col gap-2 border-t border-primary pt-3">
            <div className="flex flex-wrap items-start justify-between gap-2">
                <div className="flex flex-col gap-0.5">
                    <h4 className="m-0 text-xs font-semibold text-default">GitHub team role sync</h4>
                    <p className="m-0 max-w-2xl text-[11px] leading-snug text-tertiary">
                        Sync GitHub organization teams into PostHog roles so agents and features can resolve team
                        ownership and members. Roles created from GitHub stay in sync automatically, while pre-existing
                        PostHog roles ask before changing members.
                    </p>
                </div>
                {hasGitHub && (
                    <LemonButton
                        size="xsmall"
                        type="secondary"
                        icon={<IconRefresh />}
                        loading={syncOutcomeLoading || backgroundSyncActive}
                        disabledReason={
                            !canManageMappings ? 'Only organization admins can sync GitHub teams' : undefined
                        }
                        onClick={syncGithubTeams}
                        data-attr="signals-github-teams-sync-now"
                    >
                        {backgroundSyncActive ? 'Syncing teams' : 'Sync GitHub teams'}
                    </LemonButton>
                )}
            </div>
            {initialLoading ? (
                <LemonSkeleton className="h-8 w-full rounded" />
            ) : loadError ? (
                <div className="flex flex-wrap items-center gap-2">
                    <p className="m-0 text-xs text-secondary">Couldn't load GitHub team role mappings.</p>
                    <LemonButton size="xsmall" type="secondary" onClick={reloadAll}>
                        Try again
                    </LemonButton>
                </div>
            ) : (
                <>
                    {syncOutcome?.skipped_missing_members_permission && (
                        <LemonBanner type="warning">
                            Your GitHub App installation needs organization Members: Read permission to sync team
                            rosters automatically. You can still map GitHub teams to PostHog roles manually below.
                        </LemonBanner>
                    )}
                    {roles !== null && roles.length === 0 && (
                        <p className="m-0 text-xs text-secondary">
                            No PostHog roles exist in this organization yet.{' '}
                            {hasGitHub ? 'Sync GitHub teams above or ' : 'Connect GitHub above to sync teams or '}
                            <Link to={urls.settings('organization-roles')}>create roles in organization settings</Link>.
                        </p>
                    )}
                    {rows.length === 0 ? (
                        <p className="m-0 text-[11px] leading-snug text-tertiary">
                            {hasGitHub
                                ? 'No GitHub teams mapped yet. Click Sync GitHub teams above or add a mapping below.'
                                : 'No GitHub teams mapped yet. Connect GitHub above to sync organization teams, or add a mapping below.'}
                        </p>
                    ) : (
                        <div className="flex flex-col gap-1">
                            {pagination.dataSourcePage.map((row) => (
                                <MappingRow key={row.key} row={row} />
                            ))}
                            <PaginationControl {...pagination} nouns={['team', 'teams']} />
                        </div>
                    )}
                    <AddMappingRow />
                </>
            )}
        </div>
    )
}
