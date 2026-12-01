import { useActions, useValues } from 'kea'

import { LemonBanner, LemonButton, LemonCheckbox, LemonSkeleton, LemonTable } from '@posthog/lemon-ui'

import { TZLabel } from 'lib/components/TZLabel'
import { useFeatureFlag } from 'lib/hooks/useFeatureFlag'
import { LemonModal } from 'lib/lemon-ui/LemonModal'
import { fullNameOrEmail } from 'lib/utils/strings'
import { userLogic } from 'scenes/userLogic'

import { membersLogic } from '~/models/membersLogic'

import { memberOffboardingLogic } from './memberOffboardingLogic'
import { MemberOffboardingMcpSection } from './MemberOffboardingMcpSection'
import { MemberOffboardingResourceSection } from './MemberOffboardingResourceSection'
import { MemberOffboardingTransferModal } from './MemberOffboardingTransferModal'
import { QuillMemberOffboardingModal } from './QuillMemberOffboardingModal'

export function MemberOffboardingModal(): JSX.Element {
    const {
        member,
        resources,
        resourcesLoading,
        loadError,
        removedLoading,
        savingResourcesLoading,
        publicResources,
        subscriptions,
        mcpConnections,
        acknowledged,
        acknowledgementLabel,
        removeDisabledReason,
    } = useValues(memberOffboardingLogic)
    const { close, loadResources, remove, setAcknowledged } = useActions(memberOffboardingLogic)
    const { scopedApiKeys, scopedApiKeysLoading } = useValues(membersLogic)
    const { user } = useValues(userLogic)
    const todayRailNav = useFeatureFlag('TODAY_RAIL_NAV')
    const isSelf = member?.user.uuid === user?.uuid
    const disabledReason = removedLoading ? 'Removing member…' : savingResourcesLoading ? 'Saving changes…' : undefined
    const hasResources = !resourcesLoading && !loadError && !!resources?.length
    const title = isSelf
        ? 'Leave organization?'
        : `Remove ${member ? fullNameOrEmail(member.user) : 'member'} from organization?`

    if (todayRailNav) {
        return (
            <QuillMemberOffboardingModal
                title={title}
                isSelf={isSelf}
                disabledReason={disabledReason}
                hasResources={hasResources}
            />
        )
    }

    return (
        <LemonModal
            isOpen={!!member}
            onClose={disabledReason ? undefined : close}
            title={title}
            width={hasResources ? 720 : 576}
            footer={
                <>
                    <LemonButton type="secondary" onClick={close} disabledReason={disabledReason}>
                        Cancel
                    </LemonButton>
                    <LemonButton
                        type="primary"
                        status="danger"
                        loading={removedLoading}
                        disabledReason={disabledReason || removeDisabledReason}
                        onClick={remove}
                        data-attr="confirm-org-member-offboarding"
                    >
                        {isSelf ? 'Leave' : 'Remove'}
                    </LemonButton>
                </>
            }
        >
            <p className="last:mb-0">
                {isSelf
                    ? 'Are you sure you want to leave this organization? This cannot be undone. If you leave, you will no longer have access to this organization.'
                    : 'The user will no longer have access to this organization.'}
            </p>
            {resourcesLoading ? (
                <LemonSkeleton className="h-12" />
            ) : loadError ? (
                <LemonBanner type="warning" action={{ children: 'Retry', onClick: loadResources }}>
                    Couldn't load shared resources and subscriptions. You can still remove the member. Their public
                    links and subscriptions will stay unchanged. Their MCP connections will still be disconnected.
                </LemonBanner>
            ) : hasResources ? (
                <div className="space-y-6">
                    {publicResources.length > 0 && (
                        <MemberOffboardingResourceSection resources={publicResources} kind="public" />
                    )}
                    {subscriptions.length > 0 && (
                        <MemberOffboardingResourceSection resources={subscriptions} kind="subscriptions" />
                    )}
                    {mcpConnections.length > 0 && (
                        <MemberOffboardingMcpSection resources={mcpConnections} isSelf={isSelf} />
                    )}
                </div>
            ) : null}
            <MemberOffboardingTransferModal />
            {!scopedApiKeysLoading && (!scopedApiKeys || scopedApiKeys.keys.length > 0) && (
                <section className="mt-6 space-y-3">
                    <h3>Personal API keys</h3>
                    {scopedApiKeys ? (
                        <>
                            <p className="text-warning">
                                These keys will lose access to this organization and stop working immediately. Check any
                                services that depend on them before continuing.
                            </p>
                            <LemonTable
                                dataSource={scopedApiKeys.keys}
                                columns={[
                                    { title: 'Name', dataIndex: 'name', key: 'name' },
                                    {
                                        title: 'Last used',
                                        dataIndex: 'last_used_at',
                                        key: 'last_used_at',
                                        render: (lastUsed) => (lastUsed ? <TZLabel time={lastUsed} /> : 'Never'),
                                    },
                                ]}
                            />
                        </>
                    ) : (
                        <p className="text-warning">
                            Couldn't load this member's personal API keys. Any keys they have will lose access to this
                            organization and stop working.
                        </p>
                    )}
                </section>
            )}
            {acknowledgementLabel && (
                <LemonCheckbox
                    className="mt-6"
                    bordered
                    fullWidth
                    checked={acknowledged}
                    onChange={setAcknowledged}
                    label={acknowledgementLabel}
                    data-attr="org-member-offboarding-acknowledge"
                />
            )}
        </LemonModal>
    )
}
