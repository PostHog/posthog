import { router } from 'kea-router'
import posthog from 'posthog-js'

import { lemonToast } from 'lib/lemon-ui/LemonToast/LemonToast'
import { urls } from 'scenes/urls'

import { featureFlagReplicationLinksList } from 'products/feature_flags/frontend/generated/api'

/** After a flag is created in a project that sends flags, offer to set up its replication as a next step. */
export async function offerReplicationAfterCreate(teamId: number, flagId: number): Promise<void> {
    let links
    try {
        links = await featureFlagReplicationLinksList(String(teamId))
    } catch {
        return
    }
    if (!links.some((link) => link.source_project?.id === teamId)) {
        return
    }
    lemonToast.info('This project sends flags to other projects. Choose where this flag replicates to.', {
        button: {
            label: 'Set up replication',
            action: () => {
                // pinned: analytics event name, renaming breaks dashboards
                posthog.capture('feature flag replication offered after create clicked')
                router.actions.push(urls.featureFlag(flagId), { tab: 'projects' })
            },
        },
    })
}
