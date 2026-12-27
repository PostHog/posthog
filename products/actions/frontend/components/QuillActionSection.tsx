import { Collapsible, CollapsibleContent, CollapsibleHeader, CollapsibleTrigger, Text } from '@posthog/quill'

/** One section of the action page: a title and a line of description, with a chevron that opens and closes it. */
export function QuillActionSection({
    title,
    description,
    children,
}: {
    title: string
    description: React.ReactNode
    children: React.ReactNode
}): JSX.Element {
    return (
        <Collapsible defaultOpen className="rounded-md border border-border p-4">
            <CollapsibleHeader>
                <CollapsibleTrigger iconOnly>{`Toggle ${title.toLowerCase()}`}</CollapsibleTrigger>
                <div className="flex min-w-0 flex-col gap-0.5">
                    <Text size="sm" weight="semibold" render={<span className="m-0" />}>
                        {title}
                    </Text>
                    <Text size="xs" variant="muted" render={<span className="m-0" />}>
                        {description}
                    </Text>
                </div>
            </CollapsibleHeader>
            {/* Quill underlines every link in collapsible content, a style meant for prose. These sections hold
                tables and forms, so their links and link buttons keep their own styles. */}
            <CollapsibleContent className="flex flex-col gap-2 pt-4 [&_a]:no-underline">{children}</CollapsibleContent>
        </Collapsible>
    )
}
