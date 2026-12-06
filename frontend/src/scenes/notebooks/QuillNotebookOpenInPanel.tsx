import { IconNotebook } from '@posthog/icons'
import { Button, Empty, EmptyContent, EmptyDescription, EmptyHeader, EmptyMedia, EmptyTitle } from '@posthog/quill'

export function QuillNotebookOpenInPanel({ onOpenHere }: { onOpenHere: () => void }): JSX.Element {
    return (
        <Empty data-quill className="flex-1">
            <EmptyHeader>
                <EmptyMedia variant="icon">
                    <IconNotebook />
                </EmptyMedia>
                <EmptyTitle>This notebook is open in the side panel</EmptyTitle>
                <EmptyDescription>
                    Keep it beside you as you move around PostHog, or close the panel to edit it here.
                </EmptyDescription>
            </EmptyHeader>
            <EmptyContent>
                <Button variant="outline" onClick={onOpenHere} data-attr="notebook-open-here-instead">
                    Open it here instead
                </Button>
            </EmptyContent>
        </Empty>
    )
}
