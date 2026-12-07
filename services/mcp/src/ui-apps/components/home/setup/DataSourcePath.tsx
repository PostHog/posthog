import { ExternalLink } from 'lucide-react'

import * as workflowsHoggie from '@posthog/brand/hoggies/png/workflows'

import { type HomeTrack, trackAction } from '../track'
import { LinkButton } from './LinkButton'
import type { OpenLink } from './open-link'
import { SetupCard } from './SetupCard'

export function DataSourcePath({
    url,
    openLink,
    track,
}: {
    url: string
    openLink: OpenLink
    track: HomeTrack
}): JSX.Element {
    return (
        <SetupCard title="Connect a data source" image={workflowsHoggie}>
            <LinkButton url={url} openLink={openLink} onOpen={() => trackAction(track, 'open_data_source')}>
                Choose a source in PostHog
                <ExternalLink />
            </LinkButton>
        </SetupCard>
    )
}
