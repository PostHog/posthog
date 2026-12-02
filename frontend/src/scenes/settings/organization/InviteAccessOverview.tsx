import { useActions, useValues } from 'kea'
import { router } from 'kea-router'

import { IconOpenSidebar } from '@posthog/icons'
import { LemonButton, LemonSkeleton, LemonTag, LemonTagType } from '@posthog/lemon-ui'

import { OrganizationMembershipLevel } from 'lib/constants'
import { LemonLabel } from 'lib/lemon-ui/LemonLabel'
import { InviteAccessSummary } from 'lib/logic/inviteAccessSummary'
import { inviteLogic } from 'lib/logic/inviteLogic'
import { organizationLogic } from 'scenes/organizationLogic'
import { urls } from 'scenes/urls'

import { sidePanelStateLogic } from '~/layout/navigation-3000/sidepanel/sidePanelStateLogic'
import { AccessControlLevel, SidePanelTab } from '~/types'

const PROJECT_ACCESS_LABELS: Record<string, { label: string; type: LemonTagType }> = {
    [AccessControlLevel.Admin]: { label: 'Admin', type: 'success' },
    [AccessControlLevel.Member]: { label: 'Member', type: 'success' },
    [AccessControlLevel.None]: { label: 'No access', type: 'danger' },
}

function AccessRow({ label, info, children }: { label: string; info?: string; children: JSX.Element }): JSX.Element {
    return (
        <>
            <LemonLabel info={info} className="font-normal text-secondary">
                {label}
            </LemonLabel>
            <div className="flex flex-wrap items-center gap-2 min-w-0">{children}</div>
        </>
    )
}

export function InviteAccessOverview({ summary }: { summary: InviteAccessSummary }): JSX.Element {
    const { currentOrganization } = useValues(organizationLogic)
    const { inviteDashboardId, projectAccessControlsLoading, dashboardAccessControlsLoading, accessControlAvailable } =
        useValues(inviteLogic)
    const { hideInviteModal } = useActions(inviteLogic)
    const { openSidePanel } = useActions(sidePanelStateLogic)

    const projectAccess = summary.project ? PROJECT_ACCESS_LABELS[summary.project.access] : null

    return (
        <div
            className="grid grid-cols-[minmax(0,auto)_1fr] items-center gap-x-4 gap-y-2"
            data-attr="invite-access-overview"
        >
            <AccessRow label="Organization">
                <span>
                    {OrganizationMembershipLevel[summary.organizationLevel]} of{' '}
                    <strong>{currentOrganization?.name ?? 'this organization'}</strong>
                </span>
            </AccessRow>
            {summary.project && (
                <AccessRow label={summary.project.name} info="Access to this project when they join">
                    {projectAccess ? (
                        <LemonTag type={projectAccess.type}>{projectAccess.label}</LemonTag>
                    ) : projectAccessControlsLoading ? (
                        <LemonSkeleton className="h-5 w-16" />
                    ) : (
                        <span className="text-secondary">Couldn't check</span>
                    )}
                </AccessRow>
            )}
            {summary.otherProjects ? (
                summary.otherProjects.total > 0 && (
                    <AccessRow label="Other projects" info="Projects they can open when they join">
                        <span>
                            {summary.otherProjects.reachable} of {summary.otherProjects.total}
                        </span>
                    </AccessRow>
                )
            ) : projectAccessControlsLoading ? (
                <AccessRow label="Other projects">
                    <LemonSkeleton className="h-5 w-16" />
                </AccessRow>
            ) : null}
            {summary.dashboard && (
                <AccessRow
                    label="This dashboard"
                    info={
                        summary.project?.access === AccessControlLevel.None
                            ? 'They need access to the project to see this dashboard'
                            : "Set by this dashboard's access control and the project's default for dashboards"
                    }
                >
                    {summary.dashboard === 'unknown' && dashboardAccessControlsLoading ? (
                        <LemonSkeleton className="h-5 w-16" />
                    ) : (
                        <>
                            {summary.dashboard === 'can_view' ? (
                                <LemonTag type="success">Can view</LemonTag>
                            ) : summary.dashboard === 'no_access' ? (
                                <LemonTag type="danger">No access</LemonTag>
                            ) : (
                                <span className="text-secondary">Couldn't check</span>
                            )}
                            {accessControlAvailable &&
                                summary.project?.access !== AccessControlLevel.None &&
                                inviteDashboardId !== null && (
                                    <LemonButton
                                        size="xsmall"
                                        type="tertiary"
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
                                )}
                        </>
                    )}
                </AccessRow>
            )}
        </div>
    )
}
