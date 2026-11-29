import { useActions, useValues } from 'kea'

import { IconPlus, IconX } from '@posthog/icons'
import { LemonButton, LemonInput, LemonSelect, LemonSkeleton, LemonTag, Tooltip } from '@posthog/lemon-ui'

import { integrationsLogic } from 'lib/integrations/integrationsLogic'
import { PaginationControl, usePagination } from 'lib/lemon-ui/PaginationControl'
import { userLogic } from 'scenes/userLogic'

import type { OrganizationMemberType } from '~/types'

import type { GitHubMemberMappingApi } from 'products/signals/frontend/generated/api.schemas'

import { githubMemberMappingsLogic } from '../../logics/githubMemberMappingsLogic'

const MEMBER_MAPPINGS_PAGE_SIZE = 10

function formatMemberLabel(
    firstName: string | null | undefined,
    lastName: string | null | undefined,
    email: string | null | undefined
): string {
    const fullName = [firstName?.trim(), lastName?.trim()].filter(Boolean).join(' ')
    if (fullName && email) {
        return `${fullName} (${email})`
    }
    return fullName || email || 'Unknown member'
}

function buildSingleMemberOption(
    id: string,
    firstName: string | null | undefined,
    lastName: string | null | undefined,
    email: string | null | undefined
): { value: string; label: string; labelInMenu: string } {
    const fullName = [firstName?.trim(), lastName?.trim()].filter(Boolean).join(' ')
    return {
        value: id,
        label: fullName || email || 'Unknown member',
        labelInMenu: formatMemberLabel(firstName, lastName, email),
    }
}

function buildMemberOptions(
    sortedMembers: OrganizationMemberType[] | null,
    mapping?: GitHubMemberMappingApi
): Array<{ value: string; label: string; labelInMenu: string }> {
    const options = (sortedMembers ?? []).map((member) =>
        buildSingleMemberOption(member.id, member.user.first_name, member.user.last_name, member.user.email)
    )
    if (mapping?.organization_member_id && !options.some((option) => option.value === mapping.organization_member_id)) {
        options.unshift(
            buildSingleMemberOption(
                mapping.organization_member_id,
                mapping.user_first_name,
                mapping.user_last_name,
                mapping.user_email
            )
        )
    }
    return options
}

function buildProposedMemberTooltip(reason: string): string {
    const base = 'Proposed match waiting for confirmation from the member or an organization admin.'
    const trimmed = reason.trim()
    return trimmed ? `${trimmed} ${base}` : base
}

function getProposalActionDisabledReason(canReview: boolean, saving: boolean): string | undefined {
    if (!canReview) {
        return 'Only organization admins or the member themselves can review this proposal'
    }
    return saving ? 'Updating mapping' : undefined
}

function getMemberSelectDisabledReason(
    isVerified: boolean,
    canManageMappings: boolean,
    saving: boolean,
    hasMembers: boolean
): string | undefined {
    if (isVerified) {
        return 'Verified through personal GitHub OAuth'
    }
    if (!canManageMappings) {
        return 'Only organization admins can change GitHub member mappings'
    }
    if (saving) {
        return 'Saving mapping'
    }
    return hasMembers ? undefined : 'Loading organization members'
}

function ProposedMemberActions({
    mapping,
    isSelf,
    disabledReason,
}: {
    mapping: GitHubMemberMappingApi
    isSelf: boolean
    disabledReason: string | undefined
}): JSX.Element {
    const { confirmMapping, rejectMapping } = useActions(githubMemberMappingsLogic)
    return (
        <div className="flex flex-wrap items-center gap-1">
            <Tooltip title={buildProposedMemberTooltip(mapping.reason)}>
                <LemonTag size="small" type="highlight">
                    Proposed
                </LemonTag>
            </Tooltip>
            <LemonButton
                size="xsmall"
                type="secondary"
                disabledReason={disabledReason}
                onClick={() => confirmMapping(mapping.id)}
                data-attr="signals-github-member-mapping-confirm"
            >
                Confirm
            </LemonButton>
            <LemonButton
                size="xsmall"
                type="secondary"
                disabledReason={disabledReason}
                onClick={() => rejectMapping(mapping.id)}
                data-attr="signals-github-member-mapping-reject"
            >
                {isSelf ? 'Not me' : 'Not them'}
            </LemonButton>
        </div>
    )
}

function MemberMappingStatus({
    mapping,
    saving,
    canManageMappings,
    isSelf,
}: {
    mapping: GitHubMemberMappingApi
    saving: boolean
    canManageMappings: boolean
    isSelf: boolean
}): JSX.Element | null {
    if (mapping.status === 'verified') {
        return (
            <Tooltip title="Verified through personal GitHub OAuth.">
                <LemonTag size="small" type="success">
                    OAuth
                </LemonTag>
            </Tooltip>
        )
    }
    if (mapping.status === 'proposed') {
        return (
            <ProposedMemberActions
                mapping={mapping}
                isSelf={isSelf}
                disabledReason={getProposalActionDisabledReason(canManageMappings || isSelf, saving)}
            />
        )
    }
    if (mapping.status === 'confirmed') {
        return (
            <Tooltip title={mapping.reason.trim() || 'Confirmed GitHub member mapping.'}>
                <LemonTag size="small" type="default">
                    Confirmed
                </LemonTag>
            </Tooltip>
        )
    }
    return null
}

function MemberMappingRow({ mapping }: { mapping: GitHubMemberMappingApi }): JSX.Element {
    const { sortedMembers, canManageMappings, savingMappingIds } = useValues(githubMemberMappingsLogic)
    const { reassignMapping } = useActions(githubMemberMappingsLogic)
    const { user } = useValues(userLogic)

    const saving = Boolean(savingMappingIds[mapping.id])
    const isVerified = mapping.status === 'verified'
    const isSelf = Boolean(user?.uuid && mapping.user_uuid === user.uuid)
    const memberOptions = buildMemberOptions(sortedMembers, mapping)
    const selectDisabledReason = getMemberSelectDisabledReason(
        isVerified,
        canManageMappings,
        saving,
        memberOptions.length > 0
    )

    return (
        <div className="flex flex-wrap items-center gap-2 py-0.5">
            <Tooltip title={mapping.reason.trim() || `@${mapping.github_login}`}>
                <span className="min-w-36 flex-1 truncate font-mono text-xs text-default" translate="no">
                    @{mapping.github_login}
                </span>
            </Tooltip>
            <MemberMappingStatus
                mapping={mapping}
                saving={saving}
                canManageMappings={canManageMappings}
                isSelf={isSelf}
            />
            <LemonSelect
                size="small"
                className="w-48 max-w-full"
                truncateText={{ maxWidthClass: 'max-w-36' }}
                dropdownMaxContentWidth
                value={mapping.organization_member_id}
                options={memberOptions}
                placeholder="Select PostHog member"
                disabledReason={selectDisabledReason}
                loading={saving}
                onChange={(memberId) => reassignMapping(mapping, memberId)}
                data-attr="signals-github-member-mapping-select"
            />
            <div className="flex w-6 shrink-0 justify-end">
                {!isVerified && (
                    <Tooltip title="Remove GitHub member mapping">
                        <LemonButton
                            size="xsmall"
                            icon={<IconX />}
                            aria-label={`Remove mapping for @${mapping.github_login}`}
                            disabledReason={getMemberSelectDisabledReason(false, canManageMappings, saving, true)}
                            onClick={() => reassignMapping(mapping, null)}
                            data-attr="signals-github-member-mapping-clear"
                        />
                    </Tooltip>
                )}
            </div>
        </div>
    )
}

function AddMemberMappingRow(): JSX.Element {
    const {
        sortedMembers,
        draftGithubLogin,
        draftMemberId,
        addingMemberMapping,
        addMemberMappingDisabledReason,
        canManageMappings,
    } = useValues(githubMemberMappingsLogic)
    const { setDraftGithubLogin, setDraftMemberId, addManualMemberMapping } = useActions(githubMemberMappingsLogic)

    const memberOptions = buildMemberOptions(sortedMembers)
    const inputDisabledReason = !canManageMappings
        ? 'Only organization admins can change GitHub member mappings'
        : addingMemberMapping
          ? 'Saving mapping'
          : undefined

    return (
        <div className="flex flex-wrap items-center gap-1 pt-1">
            <LemonInput
                size="small"
                className="min-w-44 flex-1"
                placeholder="@github-username"
                value={draftGithubLogin}
                disabledReason={inputDisabledReason}
                onChange={setDraftGithubLogin}
            />
            <LemonSelect
                size="small"
                className="w-48 max-w-full"
                truncateText={{ maxWidthClass: 'max-w-36' }}
                dropdownMaxContentWidth
                value={draftMemberId}
                options={memberOptions}
                placeholder="PostHog member"
                disabledReason={getMemberSelectDisabledReason(
                    false,
                    canManageMappings,
                    addingMemberMapping,
                    memberOptions.length > 0
                )}
                onChange={(memberId) => setDraftMemberId(memberId)}
            />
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
    const { githubIntegrations } = useValues(integrationsLogic)
    const { mappings, mappingsLoading, loadError } = useValues(githubMemberMappingsLogic)
    const { loadMappings } = useActions(githubMemberMappingsLogic)
    const resolvedMappings = mappings ?? []
    const pagination = usePagination(resolvedMappings, { pageSize: MEMBER_MAPPINGS_PAGE_SIZE, useUrl: false })
    const initialLoading = mappings === null && mappingsLoading
    const hasGitHub = githubIntegrations.length > 0

    return (
        <div className="flex flex-col gap-2 border-t border-primary pt-3">
            <div className="flex flex-col gap-0.5">
                <h4 className="m-0 text-xs font-semibold text-default">GitHub member mappings</h4>
                <p className="m-0 max-w-2xl text-[11px] leading-snug text-tertiary">
                    Link GitHub usernames to PostHog organization members so team sync, reviewer suggestions, and agents
                    recognize each person. Proposed matches wait for confirmation from the member or an organization
                    admin before updating roles.
                </p>
            </div>
            {initialLoading ? (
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
                    {resolvedMappings.length === 0 ? (
                        <p className="m-0 text-[11px] leading-snug text-tertiary">
                            {hasGitHub
                                ? 'No GitHub member mappings yet. Sync GitHub teams above or link a GitHub username below.'
                                : 'No GitHub member mappings yet. Connect GitHub above or link a GitHub username below.'}
                        </p>
                    ) : (
                        <div className="flex flex-col gap-1">
                            {pagination.dataSourcePage.map((mapping) => (
                                <MemberMappingRow key={mapping.id} mapping={mapping} />
                            ))}
                            <PaginationControl {...pagination} nouns={['member', 'members']} />
                        </div>
                    )}
                    <AddMemberMappingRow />
                </>
            )}
        </div>
    )
}
