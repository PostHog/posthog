import { useActions, useValues } from 'kea'

import { IconChevronDown, IconPlus, IconX } from '@posthog/icons'
import { LemonButton, LemonInput, LemonTag, Tooltip } from '@posthog/lemon-ui'

import { MemberSelect } from 'lib/components/MemberSelect'
import { fullNameOrEmail } from 'lib/utils/strings'
import { userLogic } from 'scenes/userLogic'

import { membersLogic } from '~/models/membersLogic'

import type { GitHubMemberMappingApi } from 'products/signals/frontend/generated/api.schemas'

import { MEMBER_MAPPING_PAGE_SIZE, githubMemberMappingsLogic } from '../../logics/githubMemberMappingsLogic'
import { GitHubMappingList } from './GitHubMappingList'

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

const MEMBER_STATUS_TAGS = {
    verified: { label: 'OAuth', type: 'success' },
    proposed: { label: 'Proposed', type: 'highlight' },
    confirmed: { label: 'Self-confirmed', type: 'default' },
    approved: { label: 'Approved for role sync', type: 'success' },
    unmatched: { label: 'Unmatched', type: 'default' },
} as const

type MemberStatus = keyof typeof MEMBER_STATUS_TAGS

const ADMIN_REVIEW_LABELS: Partial<Record<MemberStatus, string>> = {
    proposed: 'Confirm and approve',
    confirmed: 'Approve for role sync',
}

function MemberReviewActions({
    mapping,
    status,
    saving,
}: {
    mapping: GitHubMemberMappingApi
    status: MemberStatus
    saving: boolean
}): JSX.Element | null {
    const { isAdminOrOwner } = useValues(githubMemberMappingsLogic)
    const { reviewMapping } = useActions(githubMemberMappingsLogic)
    const { user } = useValues(userLogic)
    const self = user?.uuid === mapping.user_uuid
    const proposed = status === 'proposed'
    const confirmLabel = isAdminOrOwner ? ADMIN_REVIEW_LABELS[status] : self && proposed ? 'Confirm' : null
    if (!confirmLabel) {
        return null
    }

    return (
        <>
            <LemonButton
                size="xsmall"
                type="secondary"
                loading={saving}
                onClick={() => reviewMapping(mapping, 'confirm')}
                data-attr={proposed ? 'signals-github-member-mapping-confirm' : 'signals-github-member-mapping-approve'}
            >
                {confirmLabel}
            </LemonButton>
            {proposed && (
                <LemonButton
                    size="xsmall"
                    type="secondary"
                    loading={saving}
                    onClick={() => reviewMapping(mapping, 'reject')}
                    data-attr="signals-github-member-mapping-reject"
                >
                    {self ? 'Not me' : 'Not them'}
                </LemonButton>
            )}
        </>
    )
}

function MemberMappingRow({ mapping }: { mapping: GitHubMemberMappingApi }): JSX.Element {
    const { isAdminOrOwner, savingMappingIds } = useValues(githubMemberMappingsLogic)
    const { reassignMapping } = useActions(githubMemberMappingsLogic)
    const saving = Boolean(savingMappingIds[mapping.id])
    const status = mapping.status === 'confirmed' && mapping.role_sync_approved ? 'approved' : mapping.status
    const tag = MEMBER_STATUS_TAGS[status]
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
            <Tooltip title={mapping.reason}>
                <LemonTag size="small" type={tag.type}>
                    {tag.label}
                </LemonTag>
            </Tooltip>
            <MemberReviewActions mapping={mapping} status={status} saving={saving} />
            {isAdminOrOwner && status !== 'verified' ? (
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
    const { mappingPage, mappingPageLoading, page, search, loadError, isAdminOrOwner } =
        useValues(githubMemberMappingsLogic)
    const { loadMappings, setPage, setSearch } = useActions(githubMemberMappingsLogic)

    return (
        <div className="flex flex-col gap-2 border-t border-primary pt-3">
            <h4 className="m-0 text-xs font-semibold text-default">GitHub member mappings</h4>
            <p className="m-0 max-w-2xl text-[11px] leading-snug text-tertiary">
                Members can confirm their own GitHub username. To grant role membership, sync requires a personal GitHub
                OAuth connection or approval from an organization admin or owner.
            </p>
            <LemonInput
                type="search"
                size="small"
                aria-label="Search member mappings"
                placeholder="Search name, email or login"
                value={search}
                onChange={setSearch}
            />
            <GitHubMappingList
                items={[...(mappingPage?.mappings ?? [])]}
                paginationOptions={{
                    controlled: true,
                    useUrl: false,
                    pageSize: MEMBER_MAPPING_PAGE_SIZE,
                    currentPage: page,
                    entryCount: mappingPage?.count,
                    onForward:
                        page * MEMBER_MAPPING_PAGE_SIZE < (mappingPage?.count ?? 0)
                            ? () => setPage(page + 1)
                            : undefined,
                    onBackward: page > 1 ? () => setPage(page - 1) : undefined,
                }}
                noun="member"
                renderRow={(mapping) => <MemberMappingRow key={mapping.id} mapping={mapping} />}
                loading={!mappingPage && mappingPageLoading}
                retry={loadError ? () => loadMappings() : undefined}
                emptyMessage={search.trim() ? 'No matching GitHub members.' : 'No GitHub member mappings yet.'}
            >
                {isAdminOrOwner && <AddMemberMappingRow />}
            </GitHubMappingList>
        </div>
    )
}
