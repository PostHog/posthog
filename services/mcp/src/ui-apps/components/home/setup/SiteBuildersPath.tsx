import { ExternalLink } from 'lucide-react'

import { type HomeTrack, trackAction } from '../track'
import { LinkButton } from './LinkButton'
import type { OpenLink } from './open-link'
import { SetupSection } from './SetupSection'

const SITE_BUILDERS = [
    { id: 'webflow', name: 'Webflow', guideUrl: 'https://posthog.com/docs/libraries/webflow' },
    { id: 'framer', name: 'Framer', guideUrl: 'https://posthog.com/docs/libraries/framer' },
    { id: 'wordpress', name: 'WordPress', guideUrl: 'https://posthog.com/docs/libraries/wordpress' },
    { id: 'shopify', name: 'Shopify', guideUrl: 'https://posthog.com/docs/libraries/shopify' },
    { id: 'bubble', name: 'Bubble', guideUrl: 'https://posthog.com/docs/libraries/bubble' },
] as const

export function SiteBuildersPath({ openLink, track }: { openLink: OpenLink; track: HomeTrack }): JSX.Element {
    return (
        <SetupSection title="Use a site builder">
            <div className="flex flex-wrap gap-2">
                {SITE_BUILDERS.map((builder) => (
                    <LinkButton
                        key={builder.id}
                        url={builder.guideUrl}
                        openLink={openLink}
                        size="sm"
                        onOpen={() => trackAction(track, 'open_site_builder_guide', { builder: builder.id })}
                    >
                        {builder.name}
                        <span className="sr-only"> guide</span>
                        <ExternalLink />
                    </LinkButton>
                ))}
            </div>
        </SetupSection>
    )
}
