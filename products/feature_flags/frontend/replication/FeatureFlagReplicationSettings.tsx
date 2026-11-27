import { useActions, useValues } from 'kea'

import { IconTrash } from '@posthog/icons'
import { LemonButton, LemonSelect, LemonSkeleton } from '@posthog/lemon-ui'

import { RestrictionScope, useRestrictedArea } from 'lib/components/RestrictedArea'
import { TeamMembershipLevel } from 'lib/constants'
import { LemonDialog } from 'lib/lemon-ui/LemonDialog'

import { featureFlagReplicationLinksLogic } from './featureFlagReplicationLinksLogic'

export function FeatureFlagReplicationSettings(): JSX.Element {
    const { links, linksLoading, sourceLink, targetLinks, targetOptions } = useValues(featureFlagReplicationLinksLogic)
    const { addTarget, removeLink } = useActions(featureFlagReplicationLinksLogic)
    const restrictedReason = useRestrictedArea({
        scope: RestrictionScope.Project,
        minimumAccessLevel: TeamMembershipLevel.Admin,
    })

    if (links === null) {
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
                    Receives flags from <strong>{sourceLink.source_project.name}</strong>
                </span>
                <LemonButton
                    size="small"
                    status="danger"
                    icon={<IconTrash />}
                    tooltip="Stop receiving flags"
                    disabledReason={restrictedReason}
                    loading={linksLoading}
                    onClick={() => confirmRemove(sourceLink.id, sourceLink.source_project.name)}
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
                                Sends flags to <strong>{link.target_project.name}</strong>
                            </span>
                            <LemonButton
                                size="small"
                                status="danger"
                                icon={<IconTrash />}
                                tooltip="Stop sending flags"
                                disabledReason={restrictedReason}
                                loading={linksLoading}
                                onClick={() => confirmRemove(link.id, link.target_project.name)}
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
