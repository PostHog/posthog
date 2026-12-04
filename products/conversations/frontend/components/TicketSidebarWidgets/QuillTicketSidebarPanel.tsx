import { Card, Collapsible, CollapsibleContent, CollapsibleTrigger } from '@posthog/quill'

import type { TicketSidebarPanelProps } from './TicketSidebarPanel'

export function QuillTicketSidebarPanel({
    title,
    meta,
    defaultOpen = false,
    onOpenChange,
    children,
}: TicketSidebarPanelProps): JSX.Element {
    return (
        <Card size="sm" className="gap-0 overflow-hidden p-0">
            <Collapsible defaultOpen={defaultOpen} onOpenChange={onOpenChange}>
                <CollapsibleTrigger className="h-auto w-full justify-between rounded-none px-3 py-2.5 text-sm font-semibold">
                    <span className="flex min-w-0 items-center gap-1.5">
                        <span className="truncate">{title}</span>
                        {meta ? <span className="shrink-0 font-normal text-muted-foreground">{meta}</span> : null}
                    </span>
                </CollapsibleTrigger>
                <CollapsibleContent className="border-t border-border px-3 py-3 text-xs">{children}</CollapsibleContent>
            </Collapsible>
        </Card>
    )
}
