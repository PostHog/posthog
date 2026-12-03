import { useActions, useValues } from 'kea'

import { IconPlus, IconRefresh, IconX } from '@posthog/icons'
import { LemonBanner, LemonButton, LemonInput, LemonSelect, LemonTag, Link } from '@posthog/lemon-ui'

import { urls } from 'scenes/urls'

import type { RoleSyncActionModeEnumApi } from 'products/signals/frontend/generated/api.schemas'

import { GitHubRoleMappingRow, githubRoleMappingsLogic } from '../../logics/githubRoleMappingsLogic'
import { GitHubMappingList } from './GitHubMappingList'

const ROLE_STATUS_TAGS = {
    orphaned: { label: 'Team unavailable', type: 'warning' },
    auto: { label: 'Auto-sync on', type: 'success' },
    proposed: { label: 'Proposed', type: 'highlight' },
    manual: null,
} as const

const SYNC_ACTIONS = {
    manual: { label: 'Pause sync', attr: 'signals-github-role-pause-sync' },
    once: { label: 'Sync once', attr: 'signals-github-role-sync-once' },
    auto: { label: 'Keep in sync', attr: 'signals-github-role-keep-in-sync' },
}

function RoleSyncActions({ row, savingReason }: { row: GitHubRoleMappingRow; savingReason?: string }): JSX.Element {
    const { applyReferenceSync } = useActions(githubRoleMappingsLogic)
    const modes: RoleSyncActionModeEnumApi[] =
        row.sync_mode === 'auto' ? ['manual'] : row.orphaned_at ? [] : ['once', 'auto']
    const needsRefresh =
        !/^\d+$/.test(row.provider_role_id) || (!row.last_synced_at && row.provider_role_id === row.provider_role_slug)
    return (
        <>
            {modes.map((mode) => (
                <LemonButton
                    key={mode}
                    size="xsmall"
                    type="secondary"
                    onClick={() => applyReferenceSync(row, mode)}
                    disabledReason={
                        mode !== 'manual' && needsRefresh ? 'Sync GitHub teams first to find this team' : savingReason
                    }
                    data-attr={SYNC_ACTIONS[mode].attr}
                >
                    {SYNC_ACTIONS[mode].label}
                </LemonButton>
            ))}
        </>
    )
}

function MappingRow({ row }: { row: GitHubRoleMappingRow }): JSX.Element {
    const { roleOptions, isAdminOrOwner, savingReferenceIds } = useValues(githubRoleMappingsLogic)
    const { setTeamRole } = useActions(githubRoleMappingsLogic)
    const saving = Boolean(savingReferenceIds[row.id])
    const savingReason = saving ? 'Saving mapping' : undefined
    const tag = ROLE_STATUS_TAGS[row.orphaned_at ? 'orphaned' : row.sync_mode]
    const roleName = roleOptions.find(({ value }) => value === row.role)?.label

    return (
        <div className="flex flex-wrap items-center gap-2 py-0.5">
            <span
                className="min-w-36 flex-1 truncate font-mono text-xs text-default"
                translate="no"
                title={row.match_reason || row.handle}
            >
                {row.handle}
            </span>
            {tag && (
                <LemonTag size="small" type={tag.type}>
                    {tag.label}
                </LemonTag>
            )}
            {isAdminOrOwner ? (
                <>
                    <RoleSyncActions row={row} savingReason={savingReason} />
                    <LemonSelect
                        size="small"
                        className="w-48"
                        value={row.role}
                        options={roleOptions}
                        placeholder="Select PostHog role"
                        disabledReason={row.orphaned_at ? 'This team is unavailable' : savingReason}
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

function RoleMappingList(): JSX.Element {
    const { roleOptions, rows, initialLoading, loadError, syncOutcome, isAdminOrOwner } =
        useValues(githubRoleMappingsLogic)
    const { reloadAll } = useActions(githubRoleMappingsLogic)
    const hasRoles = roleOptions.length > 0
    const emptyMessage = hasRoles ? (
        'No GitHub teams mapped yet.'
    ) : isAdminOrOwner ? (
        <>
            <Link to={urls.settings('organization-roles')}>Create an organization role</Link> to map your first team.
        </>
    ) : (
        'An organization admin or owner can create a role to map your first team.'
    )

    return (
        <GitHubMappingList
            items={rows}
            noun="team"
            renderRow={(row) => <MappingRow key={row.id} row={row} />}
            loading={initialLoading}
            retry={loadError ? reloadAll : undefined}
            emptyMessage={emptyMessage}
            notice={
                syncOutcome?.skipped_missing_members_permission && (
                    <LemonBanner type="warning">
                        Grant the GitHub App read access to organization members to sync team rosters.
                    </LemonBanner>
                )
            }
        >
            {isAdminOrOwner && hasRoles && <AddMappingRow />}
        </GitHubMappingList>
    )
}

export function GitHubRoleMappings(): JSX.Element {
    const { syncOutcomeLoading, syncStatus, isAdminOrOwner } = useValues(githubRoleMappingsLogic)
    const { syncGithubTeams } = useActions(githubRoleMappingsLogic)
    const running = syncStatus === 'running'
    const failed = syncStatus === 'failed'
    return (
        <div className="flex flex-col gap-2 border-t border-primary pt-3">
            <div className="flex flex-wrap items-center justify-between gap-2">
                <h4 className="m-0 text-xs font-semibold text-default">GitHub team role sync</h4>
                {isAdminOrOwner && (
                    <LemonButton
                        size="xsmall"
                        type="secondary"
                        icon={<IconRefresh />}
                        loading={syncOutcomeLoading || running}
                        onClick={syncGithubTeams}
                        data-attr="signals-github-teams-sync-now"
                    >
                        {running ? 'Syncing teams' : failed ? 'Retry sync' : 'Sync GitHub teams'}
                    </LemonButton>
                )}
            </div>
            <p className="m-0 max-w-2xl text-[11px] leading-snug text-tertiary">
                Match GitHub teams to existing <Link to={urls.settings('organization-roles')}>organization roles</Link>.
                Syncing a roster adds approved team members and removes people outside the approved roster from the
                role.
            </p>
            {failed && (
                <LemonBanner type="error">GitHub team sync failed. Your mappings may be out of date.</LemonBanner>
            )}
            <RoleMappingList />
        </div>
    )
}
