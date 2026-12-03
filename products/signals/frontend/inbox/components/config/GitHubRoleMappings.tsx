import { useActions, useValues } from 'kea'

import { IconPlus, IconRefresh, IconX } from '@posthog/icons'
import { LemonBanner, LemonButton, LemonInput, LemonSelect, LemonSkeleton, LemonTag, Link } from '@posthog/lemon-ui'

import { PaginationControl, usePagination } from 'lib/lemon-ui/PaginationControl'
import { urls } from 'scenes/urls'

import { GitHubRoleMappingRow, githubRoleMappingsLogic } from '../../logics/githubRoleMappingsLogic'

function MappingRow({ row }: { row: GitHubRoleMappingRow }): JSX.Element {
    const { roleOptions, isAdminOrOwner, savingReferenceIds } = useValues(githubRoleMappingsLogic)
    const { setTeamRole, applyReferenceSync } = useActions(githubRoleMappingsLogic)
    const saving = Boolean(savingReferenceIds[row.id])
    const savingReason = saving ? 'Saving mapping' : undefined
    const orphaned = Boolean(row.orphaned_at)
    const automatic = row.sync_mode === 'auto'
    const roleName = roleOptions.find(({ value }) => value === row.role)?.label
    const syncDisabledReason = /^\d+$/.test(row.provider_role_id)
        ? savingReason
        : 'Sync GitHub teams first to find this team'

    return (
        <div className="flex flex-wrap items-center gap-2 py-0.5">
            <span
                className="min-w-36 flex-1 truncate font-mono text-xs text-default"
                translate="no"
                title={row.match_reason || row.handle}
            >
                {row.handle}
            </span>
            {orphaned ? (
                <LemonTag size="small" type="warning">
                    Deleted on GitHub
                </LemonTag>
            ) : automatic ? (
                <LemonTag size="small" type="success">
                    Auto-sync on
                </LemonTag>
            ) : (
                row.sync_mode === 'proposed' && (
                    <LemonTag size="small" type="highlight">
                        Proposed
                    </LemonTag>
                )
            )}
            {isAdminOrOwner ? (
                <>
                    {automatic ? (
                        <LemonButton
                            size="xsmall"
                            type="secondary"
                            disabledReason={savingReason}
                            onClick={() => applyReferenceSync(row, 'manual')}
                        >
                            Pause sync
                        </LemonButton>
                    ) : (
                        !orphaned && (
                            <>
                                <LemonButton
                                    size="xsmall"
                                    type="secondary"
                                    disabledReason={syncDisabledReason}
                                    onClick={() => applyReferenceSync(row, 'once')}
                                    data-attr="signals-github-role-sync-once"
                                >
                                    Sync once
                                </LemonButton>
                                <LemonButton
                                    size="xsmall"
                                    type="secondary"
                                    disabledReason={syncDisabledReason}
                                    onClick={() => applyReferenceSync(row, 'auto')}
                                    data-attr="signals-github-role-keep-in-sync"
                                >
                                    Keep in sync
                                </LemonButton>
                            </>
                        )
                    )}
                    <LemonSelect
                        size="small"
                        className="w-48"
                        value={row.role}
                        options={roleOptions}
                        placeholder="Select PostHog role"
                        disabledReason={orphaned ? 'This team was deleted on GitHub' : savingReason}
                        loading={saving}
                        onChange={(roleId) => setTeamRole(row, roleId)}
                        data-attr="signals-github-role-mapping-select"
                    />
                    <LemonButton
                        size="xsmall"
                        icon={<IconX />}
                        tooltip="Unlink team and keep the PostHog role"
                        aria-label={`Remove mapping for ${row.handle}`}
                        disabledReason={savingReason}
                        onClick={() => setTeamRole(row, null)}
                        data-attr="signals-github-role-mapping-clear"
                    />
                </>
            ) : (
                <span className="w-48 truncate text-xs" title={roleName}>
                    {roleName}
                </span>
            )}
        </div>
    )
}

function AddMappingRow(): JSX.Element {
    const {
        roleOptions,
        draftTeamHandle,
        draftRoleId,
        addingMapping,
        addMappingDisabledReason,
        defaultGithubOrganization,
    } = useValues(githubRoleMappingsLogic)
    const { setDraftTeamHandle, setDraftRoleId, addManualMapping } = useActions(githubRoleMappingsLogic)
    const savingReason = addingMapping ? 'Saving mapping' : undefined
    return (
        <div className="flex flex-wrap items-center gap-1 pt-1">
            <LemonInput
                size="small"
                className="min-w-44 flex-1"
                placeholder={`@${defaultGithubOrganization ?? 'organization'}/team-slug`}
                value={draftTeamHandle}
                disabledReason={savingReason}
                onChange={setDraftTeamHandle}
            />
            <LemonSelect
                size="small"
                className="w-48"
                value={draftRoleId}
                options={roleOptions}
                placeholder="PostHog role"
                disabledReason={savingReason}
                onChange={setDraftRoleId}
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
    const {
        githubIntegrations,
        roleOptions,
        rows,
        initialLoading,
        loadError,
        syncOutcome,
        syncOutcomeLoading,
        backgroundSyncActive,
        isAdminOrOwner,
    } = useValues(githubRoleMappingsLogic)
    const { reloadAll, syncGithubTeams } = useActions(githubRoleMappingsLogic)
    const pagination = usePagination(rows, { pageSize: 10, useUrl: false })
    return (
        <div className="flex flex-col gap-2 border-t border-primary pt-3">
            <div className="flex flex-wrap items-center justify-between gap-2">
                <h4 className="m-0 text-xs font-semibold text-default">GitHub team role sync</h4>
                {isAdminOrOwner && githubIntegrations.length > 0 && (
                    <LemonButton
                        size="xsmall"
                        type="secondary"
                        icon={<IconRefresh />}
                        loading={syncOutcomeLoading || backgroundSyncActive}
                        onClick={syncGithubTeams}
                        data-attr="signals-github-teams-sync-now"
                    >
                        {backgroundSyncActive ? 'Syncing teams' : 'Sync GitHub teams'}
                    </LemonButton>
                )}
            </div>
            <p className="m-0 max-w-2xl text-[11px] leading-snug text-tertiary">
                Match GitHub teams to existing <Link to={urls.settings('organization-roles')}>organization roles</Link>.
                Syncing a roster adds approved team members and removes people outside the approved roster from the
                role.
            </p>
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
                            Grant the GitHub App read access to organization members to sync team rosters.
                        </LemonBanner>
                    )}
                    {pagination.dataSourcePage.map((row) => (
                        <MappingRow key={row.id} row={row} />
                    ))}
                    {rows.length > 0 ? (
                        <PaginationControl {...pagination} nouns={['team', 'teams']} />
                    ) : (
                        <p className="m-0 text-xs text-secondary">
                            {roleOptions.length > 0 ? (
                                'No GitHub teams mapped yet.'
                            ) : isAdminOrOwner ? (
                                <>
                                    <Link to={urls.settings('organization-roles')}>Create an organization role</Link> to
                                    map your first team.
                                </>
                            ) : (
                                'An organization admin or owner can create a role to map your first team.'
                            )}
                        </p>
                    )}
                    {isAdminOrOwner && roleOptions.length > 0 && <AddMappingRow />}
                </>
            )}
        </div>
    )
}
