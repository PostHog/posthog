import { useValues } from 'kea'

import { LemonSkeleton } from '@posthog/lemon-ui'

import { InviteAccessSummary } from 'lib/logic/inviteAccessSummary'
import { inviteLogic } from 'lib/logic/inviteLogic'

import { AccessControlLevel } from '~/types'

function Loading(): JSX.Element {
    return <LemonSkeleton className="inline-block h-3 w-24" />
}

/** One line with the access an invitee gets on joining: this dashboard, the current project and the others. */
export function InviteAccessOverview({ summary }: { summary: InviteAccessSummary }): JSX.Element {
    const { projectAccessControlsLoading, dashboardAccessControlsLoading } = useValues(inviteLogic)

    const parts: JSX.Element[] = []

    if (summary.dashboard === 'can_view') {
        parts.push(<span key="dashboard">Can view this dashboard</span>)
    } else if (summary.dashboard === 'no_access') {
        parts.push(
            <span key="dashboard" className="text-danger">
                Can't see this dashboard
            </span>
        )
    } else if (summary.dashboard === 'unknown') {
        parts.push(
            dashboardAccessControlsLoading || projectAccessControlsLoading ? (
                <Loading key="dashboard" />
            ) : (
                <span key="dashboard">Couldn't check this dashboard</span>
            )
        )
    }

    if (summary.project) {
        const { name, access } = summary.project
        parts.push(
            access === AccessControlLevel.Admin ? (
                <span key="project">
                    Admin of <span translate="no">{name}</span>
                </span>
            ) : access === AccessControlLevel.Member ? (
                <span key="project">
                    Member of <span translate="no">{name}</span>
                </span>
            ) : access === AccessControlLevel.None ? (
                <span key="project" className="text-danger">
                    No access to <span translate="no">{name}</span>
                </span>
            ) : projectAccessControlsLoading ? (
                <Loading key="project" />
            ) : (
                <span key="project">
                    Couldn't check <span translate="no">{name}</span>
                </span>
            )
        )
    }

    if (summary.otherProjects) {
        if (summary.otherProjects.total > 0) {
            parts.push(
                <span key="other-projects">
                    <span translate="no">{summary.otherProjects.reachable}</span> of{' '}
                    <span translate="no">{summary.otherProjects.total}</span> other projects
                </span>
            )
        }
    } else if (projectAccessControlsLoading) {
        parts.push(<Loading key="other-projects" />)
    }

    return (
        <div
            className="flex flex-wrap items-center gap-x-1.5 text-xs text-secondary"
            data-attr="invite-access-overview"
        >
            {parts.map((part, index) => (
                <span key={part.key} className="flex items-center gap-x-1.5">
                    {index > 0 && <span aria-hidden>·</span>}
                    {part}
                </span>
            ))}
        </div>
    )
}
