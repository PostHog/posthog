import { IconX } from '@posthog/icons'
import {
    Button,
    Credenza,
    CredenzaBody,
    CredenzaContent,
    CredenzaDescription,
    CredenzaHeader,
    CredenzaTitle,
    Heading,
    Text,
} from '@posthog/quill'

export function QuillNotebookBtwFrame({
    presentation,
    description,
    onClose,
    attachChat,
}: {
    presentation: 'sidebar' | 'modal'
    description: string
    onClose: () => void
    attachChat: (host: HTMLDivElement | null) => void
}): JSX.Element {
    if (presentation === 'modal') {
        return (
            <Credenza open onOpenChange={(open) => !open && onClose()}>
                <CredenzaContent className="sm:max-w-160">
                    <CredenzaHeader>
                        <CredenzaTitle>BTW</CredenzaTitle>
                        <CredenzaDescription>{description}</CredenzaDescription>
                    </CredenzaHeader>
                    {/* The chat scrolls on its own, so the body is a plain box rather than a scroll area. */}
                    <CredenzaBody render={<div />}>
                        <div ref={attachChat} className="h-[65vh] min-h-0 overflow-hidden" />
                    </CredenzaBody>
                </CredenzaContent>
            </Credenza>
        )
    }

    return (
        <aside
            data-quill
            aria-label="BTW"
            className="sticky top-4 flex h-[calc(100dvh-9rem)] w-96 shrink-0 flex-col self-start overflow-hidden rounded-lg border border-border bg-card text-card-foreground"
        >
            <header className="flex items-start justify-between gap-2 border-b border-border p-4">
                <div className="flex flex-col gap-1">
                    <Heading size="sm" render={<h3 className="m-0" />}>
                        BTW
                    </Heading>
                    <Text size="xs" variant="muted" render={<p className="m-0" />}>
                        {description}
                    </Text>
                </div>
                <Button
                    size="icon"
                    onClick={onClose}
                    aria-label="Close BTW"
                    tooltip="Close BTW"
                    data-attr="notebook-btw-close"
                >
                    <IconX />
                </Button>
            </header>
            <div ref={attachChat} className="min-h-0 flex-1 overflow-hidden p-4" />
        </aside>
    )
}
