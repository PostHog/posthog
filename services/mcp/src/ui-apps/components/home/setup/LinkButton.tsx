import { type ReactNode, useState } from 'react'

import { Button, Text } from '@posthog/quill'

import type { OpenLink } from './open-link'

export function LinkButton({
    url,
    openLink,
    onOpen,
    onRefuse,
    variant = 'outline',
    size = 'default',
    children,
}: {
    url: string
    openLink: OpenLink
    onOpen?: () => void
    onRefuse?: () => void
    variant?: 'outline' | 'primary' | 'default'
    size?: 'default' | 'sm'
    children: ReactNode
}): JSX.Element {
    const [refused, setRefused] = useState(false)

    return (
        <>
            <Button
                variant={variant}
                size={size}
                // A collapsible panel underlines every link inside it, and this link is a button.
                className="self-start no-underline"
                nativeButton={false}
                render={<a href={url} target="_blank" rel="noreferrer" />}
                onClick={(event) => {
                    event.preventDefault()
                    void openLink(url).then((opened) => {
                        setRefused(!opened)
                        if (opened) {
                            onOpen?.()
                        } else {
                            onRefuse?.()
                        }
                    })
                }}
            >
                {children}
            </Button>
            {refused ? (
                <Text size="xs" variant="muted" role="status" className="w-full">
                    The page didn't open. To open it yourself, copy this link:{' '}
                    <span className="break-all select-all">{url}</span>
                </Text>
            ) : null}
        </>
    )
}
