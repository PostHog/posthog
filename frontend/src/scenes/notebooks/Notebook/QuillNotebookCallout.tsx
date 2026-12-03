import { Button, Item, ItemActions, ItemContent, ItemDescription } from '@posthog/quill'

interface QuillNotebookCalloutProps {
    children: React.ReactNode
    actionLabel: string
    onAction: () => void
    dataAttr: string
}

export function QuillNotebookCallout({
    children,
    actionLabel,
    onAction,
    dataAttr,
}: QuillNotebookCalloutProps): JSX.Element {
    return (
        <Item tone="info" size="sm" className="mb-4">
            <ItemContent>
                <ItemDescription>{children}</ItemDescription>
            </ItemContent>
            <ItemActions>
                <Button variant="outline" onClick={onAction} data-attr={dataAttr}>
                    {actionLabel}
                </Button>
            </ItemActions>
        </Item>
    )
}
