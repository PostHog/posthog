import { ExternalLink } from 'lucide-react'
import type { ReactNode } from 'react'

import { Button } from '@posthog/quill'

export function OpenLinkButton({
    url,
    onOpen,
    children = 'Open in PostHog',
}: {
    url: string
    onOpen: (url: string) => void
    children?: ReactNode
}): JSX.Element {
    return (
        <Button
            variant="outline"
            size="sm"
            render={<a href={url} target="_blank" rel="noreferrer" />}
            onClick={(event) => {
                event.preventDefault()
                onOpen(url)
            }}
        >
            {children}
            <ExternalLink data-icon="inline-end" aria-hidden />
        </Button>
    )
}
