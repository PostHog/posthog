import { IconComment } from '@posthog/icons'
import { Button, Field, Popover, PopoverContent, PopoverTrigger, Textarea } from '@posthog/quill'

export function QuillCommentBlockEditor({
    text,
    isOpen,
    onOpenChange,
    onTextChange,
}: {
    text: string
    isOpen: boolean
    onOpenChange: (open: boolean) => void
    onTextChange: (text: string) => void
}): JSX.Element {
    const label = text || 'Comment'
    return (
        <Popover open={isOpen} onOpenChange={onOpenChange}>
            <PopoverTrigger render={<Button variant="outline" className="max-w-full" title={label} />}>
                <IconComment />
                <span className="truncate">{label}</span>
            </PopoverTrigger>
            <PopoverContent align="start" className="w-80">
                <Field>
                    <Textarea
                        value={text}
                        onChange={(event) => onTextChange(event.target.value)}
                        placeholder="Write a comment…"
                        aria-label="Comment"
                        rows={2}
                        autoFocus
                        data-attr="notebook-comment-editor"
                    />
                </Field>
            </PopoverContent>
        </Popover>
    )
}
