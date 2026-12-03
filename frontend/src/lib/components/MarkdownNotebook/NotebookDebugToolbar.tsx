import { IconCode } from '@posthog/icons'
import { LemonButton } from '@posthog/lemon-ui'
import { Button } from '@posthog/quill'

import { useQuillSurface } from 'lib/ui/QuillSurface/quillSurfaceContext'

export function NotebookDebugToolbar({
    isOpen,
    drawerId,
    onToggle,
}: {
    isOpen: boolean
    drawerId: string
    onToggle: () => void
}): JSX.Element {
    const quillSurface = useQuillSurface()

    return (
        <div className="MarkdownNotebook__debug-toolbar" contentEditable={false}>
            {quillSurface ? (
                <Button
                    size="icon"
                    tooltip="Edit markdown source"
                    aria-label="Edit markdown source"
                    aria-controls={drawerId}
                    aria-expanded={isOpen}
                    onClick={onToggle}
                >
                    <IconCode />
                </Button>
            ) : (
                <LemonButton
                    size="small"
                    icon={<IconCode />}
                    active={isOpen}
                    tooltip="Edit markdown source"
                    aria-label="Edit markdown source"
                    aria-controls={drawerId}
                    aria-expanded={isOpen}
                    onClick={onToggle}
                />
            )}
        </div>
    )
}
