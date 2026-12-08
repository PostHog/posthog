import { BindLogic, useValues } from 'kea'

import { LemonBanner, LemonSkeleton } from '@posthog/lemon-ui'
import { Skeleton, Text } from '@posthog/quill'

import { useFeatureFlag } from 'lib/hooks/useFeatureFlag'
import { featureFlagLogic } from 'lib/logic/featureFlagLogic'
import { isUUIDLike } from 'lib/utils/guards'
import { organizationLogic } from 'scenes/organizationLogic'
import type { SceneExport } from 'scenes/sceneTypes'

import { QuillServiceAccountPage } from './QuillServiceAccountPage'
import { serviceAccountLogic } from './serviceAccountLogic'
import { ServiceAccountPage } from './ServiceAccountPage'

export const scene: SceneExport<{ id: string }> = {
    component: ServiceAccountScene,
}

export function ServiceAccountScene({ id: accountId }: { id: string }): JSX.Element {
    const { currentOrganization, isAdminOrOwner } = useValues(organizationLogic)
    const { receivedFeatureFlags } = useValues(featureFlagLogic)
    const enabled = useFeatureFlag('SERVICE_ACCOUNTS')
    const todayRailNav = useFeatureFlag('TODAY_RAIL_NAV')

    if (!currentOrganization || !receivedFeatureFlags) {
        return todayRailNav ? <Skeleton className="h-32" /> : <LemonSkeleton className="h-32" />
    }
    // The id goes into API paths, so a path-shaped value must not reach the page logic.
    if (!enabled || !isAdminOrOwner || !isUUIDLike(accountId)) {
        const message = !enabled
            ? 'Service accounts are not enabled for this organization.'
            : !isAdminOrOwner
              ? 'Only organization admins can manage service accounts.'
              : "This service account doesn't exist."
        return todayRailNav ? <Text size="xs">{message}</Text> : <LemonBanner type="info">{message}</LemonBanner>
    }

    const props = { organizationId: currentOrganization.id, accountId }
    return (
        <BindLogic logic={serviceAccountLogic} props={props}>
            {todayRailNav ? <QuillServiceAccountPage {...props} /> : <ServiceAccountPage {...props} />}
        </BindLogic>
    )
}
