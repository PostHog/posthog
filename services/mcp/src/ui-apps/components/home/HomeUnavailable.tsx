import { Empty, EmptyContent, EmptyDescription, EmptyHeader, EmptyMedia, EmptyTitle } from '@posthog/quill'

import { PostHogLogo } from '../PostHogLogo'
import { OpenLinkButton } from './OpenLinkButton'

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
                    <OpenLinkButton url={POSTHOG_APP_URL} onOpen={openLink}>
                        Open PostHog
                    </OpenLinkButton>
                </EmptyContent>
            </Empty>
        </div>
    )
}
