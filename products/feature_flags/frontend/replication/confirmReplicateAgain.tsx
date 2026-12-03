import { LemonDialog } from 'lib/lemon-ui/LemonDialog'

import type { FeatureFlagReplicationPreviewApi } from 'products/feature_flags/frontend/generated/api.schemas'

import { ReplicationPreviewSummary } from './ReplicationPreviewSummary'

/** Show what replicating again overwrites in a project. Resolves true when the person confirms. */
export function confirmReplicateAgain(
    preview: FeatureFlagReplicationPreviewApi,
    projectName: string
): Promise<boolean> {
    return new Promise<boolean>((resolve) => {
        LemonDialog.open({
            title: `Replicate to ${projectName} again?`,
            description: (
                <div className="flex flex-col gap-2">
                    <p className="m-0">The edits made in {projectName} since the replication stopped are replaced.</p>
                    <ReplicationPreviewSummary preview={preview} />
                </div>
            ),
            width: 640,
            primaryButton: {
                children: 'Replicate again',
                status: 'danger',
                disabledReason:
                    preview.blockers.length > 0 ? "The flag in that project can't become a replica" : undefined,
                onClick: () => resolve(true),
                'data-attr': 'feature-flag-replication-replicate-again-confirm',
            },
            secondaryButton: { children: 'Cancel' },
            onAfterClose: () => resolve(false),
        })
    })
}
