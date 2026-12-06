import { ExternalLink } from 'lucide-react'
import { useId, useState } from 'react'

import { Button, Card, CardContent, CardDescription, CardHeader, CardTitle, Text } from '@posthog/quill'

import { type HomeTrack, trackAction } from '../track'
import { CopyableText } from './CopyableText'
import { LinkButton } from './LinkButton'
import type { OpenLink } from './open-link'

// Only builders with their own page on posthog.com get a guide link.
const SITE_BUILDERS = [
    { id: 'lovable', name: 'Lovable', guideUrl: 'https://posthog.com/docs/integrations/lovable' },
    { id: 'v0', name: 'v0', guideUrl: 'https://posthog.com/docs/integrations/v0' },
    { id: 'replit', name: 'Replit', guideUrl: 'https://posthog.com/docs/integrations/replit' },
    { id: 'webflow', name: 'Webflow', guideUrl: 'https://posthog.com/docs/libraries/webflow' },
    { id: 'framer', name: 'Framer', guideUrl: 'https://posthog.com/docs/libraries/framer' },
    { id: 'wordpress', name: 'WordPress', guideUrl: 'https://posthog.com/docs/libraries/wordpress' },
    { id: 'shopify', name: 'Shopify', guideUrl: 'https://posthog.com/docs/libraries/shopify' },
    { id: 'bubble', name: 'Bubble', guideUrl: 'https://posthog.com/docs/libraries/bubble' },
    { id: 'other', name: 'Other site builder', guideUrl: null },
] as const

type SiteBuilder = (typeof SITE_BUILDERS)[number]

export function SiteBuildersPath({
    snippet,
    openLink,
    track,
}: {
    snippet: string
    openLink: OpenLink
    track: HomeTrack
}): JSX.Element {
    const panelId = useId()
    const [expanded, setExpanded] = useState<SiteBuilder['id'] | null>(null)
    const builder = SITE_BUILDERS.find((candidate) => candidate.id === expanded) ?? null

    const toggle = (id: SiteBuilder['id']): void => {
        const next = expanded === id ? null : id
        setExpanded(next)
        if (next) {
            trackAction(track, 'open_site_builder', { builder: next })
        }
    }

    return (
        <Card>
            <CardHeader>
                <CardTitle>
                    <h3>Use a site builder</h3>
                </CardTitle>
                <CardDescription>Choose the tool you built your site with to get the snippet for it.</CardDescription>
            </CardHeader>
            <CardContent className="flex flex-col gap-3">
                <div className="flex flex-wrap gap-2">
                    {SITE_BUILDERS.map((candidate) => (
                        <Button
                            key={candidate.id}
                            variant={candidate.id === expanded ? 'primary' : 'outline'}
                            size="sm"
                            aria-expanded={candidate.id === expanded}
                            aria-controls={candidate.id === expanded ? panelId : undefined}
                            onClick={() => toggle(candidate.id)}
                        >
                            {candidate.name}
                        </Button>
                    ))}
                </div>
                {builder ? (
                    <div key={builder.id} id={panelId} className="flex flex-col gap-2">
                        <Text size="sm" variant="muted">
                            {builder.guideUrl
                                ? 'Add this snippet to the <head> of your site. It includes your project token.'
                                : 'Add this snippet to the <head> of your site. Most site builders have a custom code setting for it. It includes your project token.'}
                        </Text>
                        <CopyableText
                            text={snippet}
                            label={`PostHog snippet for ${builder.guideUrl ? builder.name : 'your site builder'}`}
                            copyLabel="Copy snippet"
                            rows={6}
                            onCopy={(copied) => trackAction(track, 'copy_snippet', { copied, builder: builder.id })}
                        />
                        {builder.guideUrl ? (
                            <LinkButton
                                url={builder.guideUrl}
                                openLink={openLink}
                                onOpen={() => trackAction(track, 'open_site_builder_guide', { builder: builder.id })}
                            >
                                Open the {builder.name} guide
                                <ExternalLink />
                            </LinkButton>
                        ) : null}
                    </div>
                ) : null}
            </CardContent>
        </Card>
    )
}
