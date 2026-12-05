import { Separator } from '@posthog/quill'

import { LemonDivider } from 'lib/lemon-ui/LemonDivider'
import { useQuillSurface } from 'lib/ui/QuillSurface/quillSurfaceContext'

/** The rule between a node's summary and the content under it. */
export function NotebookNodeSeparator(): JSX.Element {
    const quillSurface = useQuillSurface()

    if (quillSurface) {
        return <Separator data-quill />
    }

    return <LemonDivider className="my-0" />
}
