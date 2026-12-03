import { Callout, CalloutContent, CalloutDescription } from '@posthog/quill'

import { useComponentPanelState } from 'lib/components/MarkdownNotebook/componentPanelContext'
import { LemonBanner } from 'lib/lemon-ui/LemonBanner'
import { useQuillSurface } from 'lib/ui/QuillSurface/quillSurfaceContext'

import type { NotebookStaleReason } from '../../Notebook/notebookNodeStalenessLogic'

const REASON_CAUSE: Record<NotebookStaleReason, string> = {
    upstream: 'an upstream cell has re-run',
    variable: 'a notebook variable changed',
}

// Journey 10: shown on a V2 cell whose inputs moved on after it last ran. Identification only:
// the action to re-run lives on the cell that caused the staleness (NotebookRunDownstreamBanner).
export function NotebookStaleCellBanner({ reason = 'upstream' }: { reason?: NotebookStaleReason }): JSX.Element | null {
    const outputOnly = useComponentPanelState()?.outputOnly
    const quillSurface = useQuillSurface()
    if (outputOnly) {
        return null
    }

    const message = (
        <>These results may be out of date because {REASON_CAUSE[reason]}. Run this cell to refresh its output data.</>
    )

    if (quillSurface) {
        return (
            <Callout tone="warning" className="mx-2 mt-1 w-auto">
                <CalloutContent>
                    <CalloutDescription className="text-xs">{message}</CalloutDescription>
                </CalloutContent>
            </Callout>
        )
    }

    return (
        <LemonBanner type="warning" className="mx-2 mt-1 p-2 text-xs" hideIcon>
            {message}
        </LemonBanner>
    )
}
