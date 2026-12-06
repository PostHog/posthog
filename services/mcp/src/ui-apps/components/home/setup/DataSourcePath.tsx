import { ExternalLink } from 'lucide-react'

import { Card, CardContent, CardDescription, CardHeader, CardTitle } from '@posthog/quill'

import { type HomeTrack, trackAction } from '../track'
import { LinkButton } from './LinkButton'
import type { OpenLink } from './open-link'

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
        <Card>
            <CardHeader>
                <CardTitle>
                    <h3>Connect a data source</h3>
                </CardTitle>
                <CardDescription>
                    Sync data from a database or a tool such as Stripe or HubSpot. You enter the connection details in
                    PostHog.
                </CardDescription>
            </CardHeader>
            <CardContent>
                <LinkButton url={url} openLink={openLink} onOpen={() => trackAction(track, 'open_data_source')}>
                    Choose a source in PostHog
                    <ExternalLink />
                </LinkButton>
            </CardContent>
        </Card>
    )
}
