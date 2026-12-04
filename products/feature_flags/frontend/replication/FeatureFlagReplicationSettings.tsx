import { useActions, useValues } from 'kea'

import { IconTrash } from '@posthog/icons'
import { LemonBanner, LemonButton, LemonSelect, LemonSkeleton } from '@posthog/lemon-ui'

import { RestrictionScope, useRestrictedArea } from 'lib/components/RestrictedArea'
import { TeamMembershipLevel } from 'lib/constants'
import { LemonDialog } from 'lib/lemon-ui/LemonDialog'

import type { ReplicationLinkProjectApi } from 'products/feature_flags/frontend/generated/api.schemas'

import { featureFlagReplicationLinksLogic } from './featureFlagReplicationLinksLogic'

function projectName(project: ReplicationLinkProjectApi | null): string {
    return project?.name ?? "a project you can't access"
}

export function FeatureFlagReplicationSettings(): JSX.Element {
    const { links, linksLoading, linksLoadFailed, sourceLink, targetLinks, targetOptions } = useValues(
        featureFlagReplicationLinksLogic
    )
    const { addTarget, removeLink, loadLinks } = useActions(featureFlagReplicationLinksLogic)
    const restrictedReason = useRestrictedArea({
        scope: RestrictionScope.Project,
        minimumAccessLevel: TeamMembershipLevel.Admin,
    })

    if (links === null) {
        if (linksLoadFailed && !linksLoading) {
            return (
                <LemonBanner
                    type="error"
                    className="max-w-160"
                    action={{
                        children: 'Try again',
                        onClick: loadLinks,
                        'data-attr': 'feature-flag-replication-links-retry',
                    }}
                >
                    Couldn't load the replication links.
                </LemonBanner>
            )
        }
        return <LemonSkeleton className="h-10 max-w-160" />
    }

    const confirmRemove = (linkId: number, projectName: string): void => {
        LemonDialog.open({
            title: `Stop replication with ${projectName}?`,
            description:
                'Flags that replicate between these projects become normal flags. Nothing is deleted, but later changes stop replicating.',
            primaryButton: {
                children: 'Stop replication',
                status: 'danger',
                onClick: () => removeLink(linkId),
                'data-attr': 'feature-flag-replication-link-remove-confirm',
            },
            secondaryButton: { children: 'Cancel' },
        })
    }

    if (sourceLink) {
        return (
            <div className="flex items-center gap-2 max-w-160">
                <span>
                    Receives flags from <strong>{projectName(sourceLink.source_project)}</strong>
                </span>
                <LemonButton
                    size="small"
                    status="danger"
                    icon={<IconTrash />}
                    tooltip="Stop receiving flags"
                    aria-label={`Stop receiving flags from ${projectName(sourceLink.source_project)}`}
                    disabledReason={restrictedReason}
                    loading={linksLoading}
                    onClick={() => confirmRemove(sourceLink.id, projectName(sourceLink.source_project))}
                    data-attr="feature-flag-replication-link-remove"
                />
            </div>
        )
    }

    return (
        <div className="flex flex-col gap-2 max-w-160">
            {targetLinks.length > 0 ? (
                <ul className="flex flex-col gap-1">
                    {targetLinks.map((link) => (
                        <li key={link.id} className="flex items-center gap-2">
                            <span>
                                Sends flags to <strong>{projectName(link.target_project)}</strong>
                            </span>
                            <LemonButton
                                size="small"
                                status="danger"
                                icon={<IconTrash />}
                                tooltip="Stop sending flags"
                                aria-label={`Stop sending flags to ${projectName(link.target_project)}`}
                                disabledReason={restrictedReason}
                                loading={linksLoading}
                                onClick={() => confirmRemove(link.id, projectName(link.target_project))}
                                data-attr="feature-flag-replication-link-remove"
                            />
                        </li>
                    ))}
                </ul>
            ) : (
                <p className="text-secondary m-0">This project doesn't send flags to other projects.</p>
            )}
            <LemonSelect<number | null>
                className="max-w-80"
                placeholder="Send flags to a project"
                value={null}
                options={targetOptions.map((project) => ({ value: project.id, label: project.name }))}
                onChange={(projectId) => projectId !== null && addTarget(projectId)}
                disabledReason={
                    restrictedReason ??
                    (linksLoading ? 'Saving…' : targetOptions.length === 0 ? 'No other projects to link' : undefined)
                }
                data-attr="feature-flag-replication-link-add"
            />
        </div>
    )
}
