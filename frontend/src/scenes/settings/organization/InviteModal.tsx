import './InviteModal.scss'

import { useActions, useValues } from 'kea'
import { Suspense } from 'react'

import { IconPlus, IconTrash } from '@posthog/icons'
import { LemonInput, LemonSelect, LemonSkeleton, LemonTextArea, Link } from '@posthog/lemon-ui'

import { useRestrictedArea } from 'lib/components/RestrictedArea'
import { RestrictionScope } from 'lib/components/RestrictedArea'
import { OrganizationMembershipLevel } from 'lib/constants'
import { useOnMountEffect } from 'lib/hooks/useOnMountEffect'
import { LemonBanner } from 'lib/lemon-ui/LemonBanner'
import { LemonButton } from 'lib/lemon-ui/LemonButton'
import { LemonModal } from 'lib/lemon-ui/LemonModal'
import { inviteLogic } from 'lib/logic/inviteLogic'
import { preflightLogic } from 'lib/logic/preflightLogic'
import { useQuillSurface } from 'lib/ui/QuillSurface/quillSurfaceContext'
import { organizationMembershipLevelIntegers } from 'lib/utils/permissioning'
import { lazyWithRetry } from 'lib/utils/retryImport'
import { pluralize } from 'lib/utils/strings'
import { isEmail } from 'lib/utils/url'
import { organizationLogic } from 'scenes/organizationLogic'
import { userLogic } from 'scenes/userLogic'

import { AvailableFeature } from '~/types'

import { ProjectAccessSelector } from './ProjectAccessSelector'
import { QuillEmailUnavailableForInvitesBanner } from './QuillEmailUnavailableForInvitesBanner'

/** Shuffled placeholder names */
const PLACEHOLDER_NAMES: string[] = [...Array(10).fill('Jane'), ...Array(10).fill('John'), 'Sonic'].sort(
    () => Math.random() - 0.5
)
export const MAX_INVITES_AT_ONCE = 20

// The invite modal mounts on every logged-in page, and these render only when inviting from a dashboard.
const InviteAccessDefaults = lazyWithRetry(() =>
    import('./InviteAccessDefaults').then((m) => ({ default: m.InviteAccessDefaults }))
)
const InviteAccessStep = lazyWithRetry(() =>
    import('./InviteAccessStep').then((m) => ({ default: m.InviteAccessStep }))
)

export function EmailUnavailableForInvitesBanner(): JSX.Element {
    const quillSurface = useQuillSurface()

    if (quillSurface) {
        return <QuillEmailUnavailableForInvitesBanner />
    }

    return (
        <LemonBanner type="info" className="my-2">
            <>
                This PostHog instance isn't{' '}
                <Link to="https://posthog.com/docs/self-host/configure/email" target="_blank" targetBlankIcon>
                    configured&nbsp;to&nbsp;send&nbsp;emails&nbsp;
                </Link>
                .<br />
                Remember to <u>share the invite link</u> with each team member you invite.
            </>
        </LemonBanner>
    )
}

export function InviteRow({
    index,
    isDeletable,
    hideProjectAccessSelector = false,
}: {
    index: number
    isDeletable: boolean
    hideProjectAccessSelector?: boolean
}): JSX.Element {
    const name = PLACEHOLDER_NAMES[index % PLACEHOLDER_NAMES.length]

    const { hasAvailableFeature } = useValues(userLogic)
    const hasAccessControl = hasAvailableFeature(AvailableFeature.ACCESS_CONTROL)

    const { invitesToSend, existingMemberInviteRows, canSubmit } = useValues(inviteLogic)
    const { updateInviteAtIndex, inviteTeamMembers, submitInvites, deleteInviteAtIndex } = useActions(inviteLogic)
    const isExistingMember = existingMemberInviteRows[index]
    const { preflight } = useValues(preflightLogic)
    const { currentOrganization } = useValues(organizationLogic)

    const myMembershipLevel = currentOrganization ? currentOrganization.membership_level : null

    const allowedLevels = myMembershipLevel
        ? organizationMembershipLevelIntegers.filter((listLevel) => listLevel <= myMembershipLevel)
        : [OrganizationMembershipLevel.Member]

    const allowedLevelsOptions = allowedLevels.map((level) => ({
        value: level,
        label: OrganizationMembershipLevel[level],
    }))

    return (
        <div className="space-y-4 bg-surface-secondary py-4 px-4 rounded-md">
            <div className="flex gap-2">
                <div className="flex-2">
                    <LemonInput
                        placeholder={`${name.toLowerCase()}@posthog.com`}
                        type="email"
                        className={`error-on-blur${!invitesToSend[index]?.isValid || isExistingMember ? ' errored' : ''}`}
                        onChange={(v) => {
                            let isValid = true
                            if (v && !isEmail(v)) {
                                isValid = false
                            }
                            updateInviteAtIndex({ target_email: v, isValid }, index)
                        }}
                        value={invitesToSend[index]?.target_email}
                        onKeyDown={(e) => {
                            if (e.key === 'Enter') {
                                submitInvites()
                            }
                        }}
                        autoFocus={index === 0}
                        data-attr="invite-email-input"
                    />
                    {isExistingMember && (
                        <div className="text-danger text-xs mt-1" data-attr="invite-email-existing-member">
                            This person is already a member of this organization
                        </div>
                    )}
                </div>
                {preflight?.email_service_available && (
                    <div className="flex-1 flex gap-1 items-center justify-between">
                        <LemonInput
                            placeholder={name}
                            className="flex-1"
                            value={invitesToSend[index].first_name}
                            onChange={(v) => {
                                updateInviteAtIndex({ first_name: v }, index)
                            }}
                            onKeyDown={(e) => {
                                if (e.key === 'Enter') {
                                    submitInvites()
                                }
                            }}
                        />
                    </div>
                )}
                {allowedLevelsOptions.length > 1 && (
                    <div className="flex-1 flex gap-1 items-center justify-between">
                        <LemonSelect
                            className="bg-bg-light"
                            fullWidth
                            data-attr="invite-row-org-member-level"
                            options={allowedLevelsOptions}
                            value={invitesToSend[index].level || allowedLevels[0]}
                            onChange={(v) => {
                                updateInviteAtIndex({ level: v }, index)
                            }}
                        />
                    </div>
                )}
                {!preflight?.email_service_available && (
                    <div className="flex-1 flex gap-1 items-center justify-between">
                        <LemonButton
                            type="primary"
                            className="flex-1"
                            disabled={!isEmail(invitesToSend[index].target_email) || !canSubmit}
                            onClick={() => {
                                inviteTeamMembers()
                            }}
                            fullWidth
                            center
                            data-attr="invite-generate-invite-link"
                        >
                            Submit
                        </LemonButton>
                    </div>
                )}

                {isDeletable && (
                    <LemonButton icon={<IconTrash />} status="danger" onClick={() => deleteInviteAtIndex(index)} />
                )}
            </div>

            {hasAccessControl && !hideProjectAccessSelector && <ProjectAccessSelector inviteIndex={index} />}
        </div>
    )
}

export function InviteTeamMatesComponent({
    hideProjectAccessSelector = false,
}: {
    hideProjectAccessSelector?: boolean
}): JSX.Element {
    const { preflight } = useValues(preflightLogic)
    const {
        invitesToSend,
        inviteContainsOwnerLevel,
        message,
        messageError,
        recipientNameError,
        showsInviteAccessSummary,
        inviteAccessSummaries,
    } = useValues(inviteLogic)
    const { appendInviteRow, updateMessage, setIsInviteConfirmed, ensureAllMembersLoaded } = useActions(inviteLogic)

    useOnMountEffect(ensureAllMembersLoaded)

    const areInvitesCreatable = invitesToSend.length + 1 < MAX_INVITES_AT_ONCE
    const areInvitesDeletable = invitesToSend.length > 1

    const { currentOrganization } = useValues(organizationLogic)

    const myMembershipLevel = currentOrganization ? currentOrganization.membership_level : null

    const allowedLevels = myMembershipLevel
        ? organizationMembershipLevelIntegers.filter((listLevel) => listLevel <= myMembershipLevel)
        : [OrganizationMembershipLevel.Member]

    const allowedLevelsOptions = allowedLevels.map((level) => ({
        value: level,
        label: OrganizationMembershipLevel[level],
    }))

    return (
        <>
            {preflight?.licensed_users_available === 0 && (
                <LemonBanner type="warning">
                    You've hit the limit of team members you can invite to your PostHog instance given your license.
                    Please contact <Link to="mailto:sales@posthog.com">sales@posthog.com</Link> to upgrade your license.
                </LemonBanner>
            )}
            <div className="deprecated-space-y-4">
                <div className="flex gap-2">
                    <b className="flex-2">Email address</b>
                    {preflight?.email_service_available && <b className="flex-1">Name (optional)</b>}
                    {allowedLevelsOptions.length > 1 && <b className="flex-1">Organization level</b>}
                    {!preflight?.email_service_available && <b className="flex-1" />}
                    {areInvitesDeletable && <b className="w-12" />}
                </div>

                {invitesToSend.map((_, index) => (
                    <InviteRow
                        hideProjectAccessSelector={hideProjectAccessSelector}
                        index={index}
                        key={index.toString()}
                        isDeletable={areInvitesDeletable}
                    />
                ))}
                {recipientNameError && (
                    <div className="text-danger text-xs" data-attr="invite-name-error">
                        {recipientNameError}
                    </div>
                )}

                <div className="mt-2 flex justify-end">
                    {areInvitesCreatable && (
                        <LemonButton type="secondary" icon={<IconPlus />} onClick={appendInviteRow}>
                            Add
                        </LemonButton>
                    )}
                </div>
            </div>
            {preflight?.email_service_available && (
                <div className="mt-4">
                    <div className="mb-2">
                        <b>Message (optional)</b>
                    </div>
                    <LemonTextArea
                        data-attr="invite-optional-message"
                        placeholder="Tell your teammates why you're inviting them to PostHog"
                        value={message}
                        onChange={(e) => updateMessage(e)}
                    />
                    {messageError && (
                        <div className="text-danger text-xs mt-1" data-attr="invite-message-error">
                            {messageError}
                        </div>
                    )}
                </div>
            )}

            {showsInviteAccessSummary && (
                <Suspense fallback={<LemonSkeleton className="h-32 mt-4" />}>
                    <InviteAccessDefaults invitesToSend={invitesToSend} inviteAccessSummaries={inviteAccessSummaries} />
                </Suspense>
            )}

            {inviteContainsOwnerLevel && (
                <div className="mt-4">
                    <b>Confirm owner-level invites</b>

                    <div className="mb-2">
                        At least one invite is for an owner level member. Please type <strong>send invites</strong> to
                        confirm that you wish to send these invites.
                    </div>
                    <LemonInput
                        type="text"
                        placeholder="send invites"
                        onChange={(value) => {
                            setIsInviteConfirmed(value.toLowerCase() === 'send invites')
                        }}
                    />
                </div>
            )}
        </>
    )
}

export function InviteModal({ isOpen, onClose }: { isOpen: boolean; onClose: () => void }): JSX.Element {
    const { user } = useValues(userLogic)
    const { currentOrganization } = useValues(organizationLogic)
    const { preflight } = useValues(preflightLogic)
    const { invitesToSend, canSubmit, isInviting, hasExistingMemberInvite, showsInviteAccessStep, inviteAccessStep } =
        useValues(inviteLogic)
    const { resetInviteRows, inviteTeamMembers, setInviteAccessStep } = useActions(inviteLogic)
    const showsAccessStep = showsInviteAccessStep && inviteAccessStep === 'access'

    const validInvitesCount = invitesToSend.filter((invite) => invite.isValid && invite.target_email).length

    const minAdminRestrictionReason = useRestrictedArea({
        minimumAccessLevel: OrganizationMembershipLevel.Admin,
        scope: RestrictionScope.Organization,
    })

    const userCannotInvite = minAdminRestrictionReason && !currentOrganization?.members_can_invite
    const submitDisabledReason = userCannotInvite
        ? "You don't have permissions to invite others."
        : hasExistingMemberInvite
          ? 'Remove people who are already members'
          : !canSubmit
            ? 'Please fill out all fields'
            : undefined
    const inviteLabel = validInvitesCount
        ? `Invite ${pluralize(validInvitesCount, 'team member')}`
        : 'Invite team members'

    return (
        <div className="InviteModal">
            <LemonModal
                isOpen={isOpen}
                onClose={() => {
                    resetInviteRows()
                    onClose()
                }}
                width={800}
                title={<>Invite others to {user?.organization?.name || 'PostHog'}</>}
                description={
                    preflight?.email_service_available ? (
                        <p>
                            Invite others to your organization to collaborate together in PostHog. An invite is specific
                            to an email address and expires after 3 days. Name can be provided for the team member's
                            convenience.{' '}
                            <Link
                                to="https://posthog.com/docs/settings/organizations#adding-new-members"
                                target="_blank"
                                targetBlankIcon
                            >
                                Docs
                            </Link>
                        </p>
                    ) : (
                        <p>
                            This PostHog instance isn't configured to send emails. In the meantime, you can generate a
                            link for each team member you want to invite. You can always invite others at a later time.{' '}
                            <strong>Make sure you share links with the organization members you want to invite.</strong>
                        </p>
                    )
                }
                footer={
                    <>
                        {!preflight?.email_service_available ? (
                            <LemonButton center type="secondary" onClick={onClose}>
                                Done
                            </LemonButton>
                        ) : (
                            <>
                                {showsAccessStep ? (
                                    <LemonButton
                                        onClick={() => setInviteAccessStep('invitees')}
                                        type="secondary"
                                        disabled={isInviting}
                                        data-attr="invite-access-back"
                                    >
                                        Back
                                    </LemonButton>
                                ) : (
                                    <LemonButton
                                        onClick={() => {
                                            resetInviteRows()
                                            onClose()
                                        }}
                                        type="secondary"
                                        disabled={isInviting}
                                    >
                                        Cancel
                                    </LemonButton>
                                )}
                                {showsInviteAccessStep && !showsAccessStep ? (
                                    <>
                                        <LemonButton
                                            onClick={() => inviteTeamMembers()}
                                            type="secondary"
                                            loading={isInviting}
                                            disabledReason={submitDisabledReason}
                                            tooltip="Send the invites with the access shown above"
                                            data-attr="invite-access-skip"
                                        >
                                            Skip, use defaults
                                        </LemonButton>
                                        <LemonButton
                                            onClick={() => setInviteAccessStep('access')}
                                            type="primary"
                                            disabledReason={isInviting ? 'Sending invites' : submitDisabledReason}
                                            data-attr="invite-access-configure"
                                        >
                                            Configure access
                                        </LemonButton>
                                    </>
                                ) : (
                                    <LemonButton
                                        onClick={() => inviteTeamMembers()}
                                        type="primary"
                                        loading={isInviting}
                                        disabledReason={submitDisabledReason}
                                        data-attr="invite-team-member-submit"
                                    >
                                        {inviteLabel}
                                    </LemonButton>
                                )}
                            </>
                        )}
                    </>
                }
            >
                {showsAccessStep ? (
                    <Suspense fallback={<LemonSkeleton className="h-32" />}>
                        <InviteAccessStep />
                    </Suspense>
                ) : (
                    <InviteTeamMatesComponent hideProjectAccessSelector={showsInviteAccessStep} />
                )}
            </LemonModal>
        </div>
    )
}
