import { useActions, useValues } from 'kea'
import { router } from 'kea-router'
import { useState } from 'react'

import { IconOpenSidebar } from '@posthog/icons'
import { LemonButton } from '@posthog/lemon-ui'

import { inviteLogic } from 'lib/logic/inviteLogic'
import { urls } from 'scenes/urls'

import { sidePanelStateLogic } from '~/layout/navigation-3000/sidepanel/sidePanelStateLogic'
import { AccessControlLevel, SidePanelTab } from '~/types'

import { InviteAccessOverview } from './InviteAccessOverview'
import { ProjectAccessSelector } from './ProjectAccessSelector'

export function InviteRowAccess({ index }: { index: number }): JSX.Element {
    const { invitesToSend, inviteAccessSummaries, accessControlAvailable, inviteDashboardId } = useValues(inviteLogic)
    const { hideInviteModal } = useActions(inviteLogic)
    const { openSidePanel } = useActions(sidePanelStateLogic)
    const [isEditing, setIsEditing] = useState(invitesToSend[index].private_project_access.length > 0)
    const summary = inviteAccessSummaries[index]

    return (
        <div className="flex flex-col gap-2" data-attr="invite-row-access">
            <div className="flex flex-wrap items-center gap-x-2">
                <InviteAccessOverview summary={summary} />
                {accessControlAvailable && !isEditing && (
                    <LemonButton
                        size="xsmall"
                        type="tertiary"
                        onClick={() => setIsEditing(true)}
                        data-attr="invite-access-change"
                    >
                        Change
                    </LemonButton>
                )}
            </div>
            {isEditing && (
                <div className="flex flex-col gap-2">
                    <ProjectAccessSelector inviteIndex={index} />
                    {inviteDashboardId !== null && summary.project?.access !== AccessControlLevel.None && (
                        <div>
                            <LemonButton
                                size="small"
                                type="secondary"
                                icon={<IconOpenSidebar />}
                                tooltip="Change who can see this dashboard. Your invites stay in the form."
                                onClick={() => {
                                    hideInviteModal()
                                    router.actions.push(urls.dashboard(inviteDashboardId))
                                    openSidePanel(SidePanelTab.AccessControl)
                                }}
                                data-attr="invite-access-open-dashboard-access-control"
                            >
                                Dashboard access
                            </LemonButton>
                        </div>
                    )}
                </div>
            )}
        </div>
    )
}
