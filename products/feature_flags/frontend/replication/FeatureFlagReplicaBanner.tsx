import { LemonBanner, Link } from '@posthog/lemon-ui'

import { urls } from 'scenes/urls'

import type { FeatureFlagType } from '~/types'

export function FeatureFlagReplicaBanner({ flag }: { flag: Pick<FeatureFlagType, 'replica_of'> }): JSX.Element | null {
    const source = flag.replica_of
    if (!source) {
        return null
    }
    return (
        <LemonBanner type="info" className="mb-4">
            Managed by{' '}
            <Link to={urls.project(source.project_id, urls.featureFlag(source.flag_id))}>
                <code>{source.flag_key}</code> in {source.project_name}
            </Link>
            . Changes there replicate here. Turning this flag on or off and changing rollout percentages only affect
            this project.
        </LemonBanner>
    )
}
