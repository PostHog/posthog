import { ExternalLink } from 'lucide-react'

import { type HomeTrack, trackAction } from '../track'
import { LinkButton } from './LinkButton'
import type { OpenLink } from './open-link'
import { SetupSection } from './SetupSection'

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
        <SetupSection title="Connect a data source">
            <LinkButton url={url} openLink={openLink} onOpen={() => trackAction(track, 'open_data_source')}>
                Choose a source in PostHog
                <ExternalLink />
            </LinkButton>
        </SetupSection>
    )
}
