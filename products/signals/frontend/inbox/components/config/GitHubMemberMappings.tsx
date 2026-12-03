import { useActions, useValues } from 'kea'

import { IconChevronDown, IconPlus, IconX } from '@posthog/icons'
import { LemonButton, LemonInput, LemonSkeleton, LemonTag, Tooltip } from '@posthog/lemon-ui'

import { MemberSelect } from 'lib/components/MemberSelect'
import { PaginationControl, usePagination } from 'lib/lemon-ui/PaginationControl'
import { fullNameOrEmail } from 'lib/utils/strings'
import { userLogic } from 'scenes/userLogic'

import { membersLogic } from '~/models/membersLogic'

import type { GitHubMemberMappingApi } from 'products/signals/frontend/generated/api.schemas'

import { githubMemberMappingsLogic } from '../../logics/githubMemberMappingsLogic'

function MemberPicker({
    membershipId,
    label = 'Select PostHog member',
    saving,
    onChange,
}: {
    membershipId: string | null
    label?: string
    saving: boolean
    onChange: (membershipId: string) => void
}): JSX.Element {
    const { sortedMembers } = useValues(membersLogic)
    const member = sortedMembers?.find(({ id }) => id === membershipId)
    return (
        <MemberSelect
            allowNone={false}
            value={member?.user.uuid ?? null}
            onChange={(user) => {
                const selected = sortedMembers?.find((item) => item.user.uuid === user?.uuid)
                if (selected) {
                    onChange(selected.id)
                }
            }}
        >
            {() => (
                <LemonButton
                    size="small"
                    type="secondary"
                    className="w-48"
                    sideIcon={<IconChevronDown />}
                    disabledReason={saving ? 'Saving mapping' : undefined}
                    data-attr="signals-github-member-mapping-select"
                >
                    <span className="truncate">{member ? fullNameOrEmail(member.user) : label}</span>
                </LemonButton>
            )}
        </MemberSelect>
    )
}

function MemberMappingRow({ mapping }: { mapping: GitHubMemberMappingApi }): JSX.Element {
    const { isAdminOrOwner, savingMappingIds } = useValues(githubMemberMappingsLogic)
    const { reviewMapping, reassignMapping } = useActions(githubMemberMappingsLogic)
    const { user } = useValues(userLogic)
    const saving = Boolean(savingMappingIds[mapping.id])
    const self = Boolean(user?.uuid && user.uuid === mapping.user_uuid)
    const proposed = mapping.status === 'proposed'
    const verified = mapping.status === 'verified'
    const label = fullNameOrEmail({
        first_name: mapping.user_first_name ?? undefined,
        last_name: mapping.user_last_name ?? undefined,
        email: mapping.user_email ?? 'Unknown member',
    })

    return (
        <div className="flex flex-wrap items-center gap-2 py-0.5">
            <span className="min-w-36 flex-1 truncate font-mono text-xs text-default" translate="no">
                @{mapping.github_login}
            </span>
            <Tooltip title={mapping.reason || undefined}>
                <LemonTag
                    size="small"
                    type={proposed ? 'highlight' : mapping.role_sync_approved ? 'success' : 'default'}
                >
                    {verified
                        ? 'OAuth'
                        : proposed
                          ? 'Proposed'
                          : mapping.role_sync_approved
                            ? 'Approved for role sync'
                            : 'Self-confirmed'}
                </LemonTag>
            </Tooltip>
            {proposed && (isAdminOrOwner || self) && (
                <>
                    <LemonButton
                        size="xsmall"
                        type="secondary"
                        loading={saving}
                        onClick={() => reviewMapping(mapping, 'confirm')}
                        data-attr="signals-github-member-mapping-confirm"
                    >
                        {isAdminOrOwner ? 'Confirm and approve' : 'Confirm'}
                    </LemonButton>
                    <LemonButton
                        size="xsmall"
                        type="secondary"
                        loading={saving}
                        onClick={() => reviewMapping(mapping, 'reject')}
                        data-attr="signals-github-member-mapping-reject"
                    >
                        {self ? 'Not me' : 'Not them'}
                    </LemonButton>
                </>
            )}
            {isAdminOrOwner && mapping.status === 'confirmed' && !mapping.role_sync_approved && (
                <LemonButton
                    size="xsmall"
                    type="secondary"
                    loading={saving}
                    onClick={() => reviewMapping(mapping, 'confirm')}
                    data-attr="signals-github-member-mapping-approve"
                >
                    Approve for role sync
                </LemonButton>
            )}
            {isAdminOrOwner && !verified ? (
                <>
                    <MemberPicker
                        membershipId={mapping.organization_member_id}
                        label={label}
                        saving={saving}
                        onChange={(memberId) => reassignMapping(mapping, memberId)}
                    />
                    <LemonButton
                        size="xsmall"
                        icon={<IconX />}
                        tooltip="Remove mapping"
                        aria-label={`Remove mapping for @${mapping.github_login}`}
                        disabledReason={saving ? 'Saving mapping' : undefined}
                        onClick={() => reassignMapping(mapping, null)}
                        data-attr="signals-github-member-mapping-clear"
                    />
                </>
            ) : (
                <span className="w-48 truncate text-xs" title={label}>
                    {label}
                </span>
            )}
        </div>
    )
}

function AddMemberMappingRow(): JSX.Element {
    const { draftGithubLogin, draftMemberId, addingMemberMapping, addMemberMappingDisabledReason } =
        useValues(githubMemberMappingsLogic)
    const { setDraftGithubLogin, setDraftMemberId, addManualMemberMapping } = useActions(githubMemberMappingsLogic)

    return (
        <div className="flex flex-wrap items-center gap-1 pt-1">
            <LemonInput
                size="small"
                className="min-w-44 flex-1"
                placeholder="@github-username"
                value={draftGithubLogin}
                disabledReason={addingMemberMapping ? 'Saving mapping' : undefined}
                onChange={setDraftGithubLogin}
            />
            <MemberPicker membershipId={draftMemberId} saving={addingMemberMapping} onChange={setDraftMemberId} />
            <LemonButton
                size="small"
                type="secondary"
                icon={<IconPlus />}
                loading={addingMemberMapping}
                disabledReason={addMemberMappingDisabledReason ?? undefined}
                onClick={addManualMemberMapping}
                data-attr="signals-github-member-mapping-add"
            >
                Add
            </LemonButton>
        </div>
    )
}

export function GitHubMemberMappings(): JSX.Element {
    const { mappings, mappingsLoading, loadError, isAdminOrOwner } = useValues(githubMemberMappingsLogic)
    const { loadMappings } = useActions(githubMemberMappingsLogic)
    const pagination = usePagination(mappings ?? [], { pageSize: 10, useUrl: false })

    return (
        <div className="flex flex-col gap-2 border-t border-primary pt-3">
            <h4 className="m-0 text-xs font-semibold text-default">GitHub member mappings</h4>
            <p className="m-0 max-w-2xl text-[11px] leading-snug text-tertiary">
                Members can confirm their own GitHub username. To grant role membership, sync requires a personal GitHub
                OAuth connection or approval from an organization admin or owner.
            </p>
            {mappings === null && mappingsLoading ? (
                <LemonSkeleton className="h-8 w-full rounded" />
            ) : loadError ? (
                <div className="flex flex-wrap items-center gap-2">
                    <p className="m-0 text-xs text-secondary">Couldn't load GitHub member mappings.</p>
                    <LemonButton size="xsmall" type="secondary" onClick={loadMappings}>
                        Try again
                    </LemonButton>
                </div>
            ) : (
                <>
                    {pagination.dataSourcePage.map((mapping) => (
                        <MemberMappingRow key={mapping.id} mapping={mapping} />
                    ))}
                    {mappings?.length ? (
                        <PaginationControl {...pagination} nouns={['member', 'members']} />
                    ) : (
                        <p className="m-0 text-xs text-secondary">No GitHub member mappings yet.</p>
                    )}
                    {isAdminOrOwner && <AddMemberMappingRow />}
                </>
            )}
        </div>
    )
}
