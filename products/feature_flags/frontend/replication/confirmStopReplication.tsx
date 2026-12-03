import { router } from 'kea-router'
import posthog from 'posthog-js'

import { LemonDialog } from 'lib/lemon-ui/LemonDialog'
import { urls } from 'scenes/urls'

import type { FeatureFlagReplicaSourceApi } from 'products/feature_flags/frontend/generated/api.schemas'

/** Ask before a save stops the replication of a replica. Resolves true when the person confirms. */
export function confirmStopReplication(source: FeatureFlagReplicaSourceApi): Promise<boolean> {
    return new Promise<boolean>((resolve) => {
        LemonDialog.open({
            title: 'Stop replication to this project?',
            description: (
                <span>
                    This flag is replicated from <code>{source.flag_key}</code> in {source.project_name}. If you edit it
                    here, replication to this project stops, and later changes in {source.project_name} won't reach it.
                </span>
            ),
            primaryButton: {
                children: 'Edit and stop replication',
                status: 'danger',
                onClick: () => {
                    // pinned: analytics event name, renaming breaks dashboards
                    posthog.capture('feature flag replica detached')
                    resolve(true)
                },
                'data-attr': 'feature-flag-replica-stop-replication',
            },
            secondaryButton: { children: 'Cancel' },
            tertiaryButton: {
                children: `Go to ${source.project_name}`,
                onClick: () => router.actions.push(urls.project(source.project_id, urls.featureFlag(source.flag_id))),
            },
            onAfterClose: () => resolve(false),
        })
    })
}
