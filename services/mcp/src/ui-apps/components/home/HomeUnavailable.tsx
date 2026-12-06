import { ExternalLink } from 'lucide-react'

import { Button, Empty, EmptyContent, EmptyDescription, EmptyHeader, EmptyMedia, EmptyTitle } from '@posthog/quill'

import { PostHogLogo } from '../PostHogLogo'

const POSTHOG_APP_URL = 'https://app.posthog.com'

export function HomeUnavailable({ openLink }: { openLink: (url: string) => void }): JSX.Element {
    return (
        <div className="mx-auto flex w-full max-w-6xl px-6 py-10">
            <Empty>
                <EmptyHeader>
                    <EmptyMedia>
                        <PostHogLogo size={32} />
                    </EmptyMedia>
                    <EmptyTitle>PostHog home isn't available here</EmptyTitle>
                    <EmptyDescription>Open PostHog to see your projects and charts.</EmptyDescription>
                </EmptyHeader>
                <EmptyContent>
                    <Button
                        variant="outline"
                        size="sm"
                        render={<a href={POSTHOG_APP_URL} target="_blank" rel="noreferrer" />}
                        onClick={(event) => {
                            event.preventDefault()
                            openLink(POSTHOG_APP_URL)
                        }}
                    >
                        Open PostHog
                        <ExternalLink />
                    </Button>
                </EmptyContent>
            </Empty>
        </div>
    )
}
