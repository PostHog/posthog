import { MouseEvent } from 'react'

import { IconWarning } from '@posthog/icons'
import {
    Button,
    Card,
    CardContent,
    Empty,
    EmptyContent,
    EmptyDescription,
    EmptyHeader,
    EmptyMedia,
    EmptyTitle,
} from '@posthog/quill'

import { LinkPrimitive } from 'lib/lemon-ui/Link'

export interface PlayerOverlayErrorAction {
    label: string
    primary?: boolean
    to?: string
    targetBlank?: boolean
    onClick?: (e: MouseEvent) => void
    'data-attr'?: string
}

export function QuillPlayerOverlayError({
    title,
    message,
    actions,
}: {
    title: string
    message: string
    actions: PlayerOverlayErrorAction[]
}): JSX.Element {
    return (
        <Card className="m-6 max-w-120 border border-border shadow-sm">
            <CardContent>
                <Empty className="border-none p-0">
                    <EmptyHeader>
                        <EmptyMedia>
                            <IconWarning className="size-10 text-destructive-foreground" />
                        </EmptyMedia>
                        <EmptyTitle>{title}</EmptyTitle>
                        <EmptyDescription>{message}</EmptyDescription>
                    </EmptyHeader>
                    <EmptyContent>
                        {actions.map(({ label, primary, to, targetBlank, onClick, 'data-attr': dataAttr }) => (
                            <Button
                                key={label}
                                variant={primary ? 'primary' : 'outline'}
                                className="w-full"
                                data-attr={dataAttr}
                                onClick={onClick}
                                render={
                                    to ? (
                                        <LinkPrimitive to={to} target={targetBlank ? '_blank' : undefined} />
                                    ) : undefined
                                }
                            >
                                {label}
                            </Button>
                        ))}
                    </EmptyContent>
                </Empty>
            </CardContent>
        </Card>
    )
}
