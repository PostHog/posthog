import { Tooltip as LemonTooltip } from '@posthog/lemon-ui'
import { Tooltip, TooltipContent, TooltipTrigger } from '@posthog/quill'

import { useQuillSurface } from 'lib/ui/QuillSurface/quillSurfaceContext'
import { isMac } from 'lib/utils/dom'

export type NotebookLinkHintRect = { top: number; left: number; width: number; height: number }

/** A link in the canvas is raw HTML, so no Tooltip can wrap it; an empty box sits over the hovered
 * link and anchors the tooltip instead. */
export function NotebookLinkHint({ rect }: { rect: NotebookLinkHintRect }): JSX.Element {
    const quillSurface = useQuillSurface()
    const title = `${isMac() ? '⌘' : 'Ctrl'} + click to open link`
    const anchor = (
        <span
            aria-hidden
            className="MarkdownNotebook__link-hint-anchor"
            style={{ top: rect.top, left: rect.left, width: rect.width, height: rect.height }}
        />
    )

    if (quillSurface) {
        return (
            <Tooltip open>
                <TooltipTrigger render={anchor} />
                <TooltipContent>{title}</TooltipContent>
            </Tooltip>
        )
    }

    return (
        <LemonTooltip visible title={title}>
            {anchor}
        </LemonTooltip>
    )
}
