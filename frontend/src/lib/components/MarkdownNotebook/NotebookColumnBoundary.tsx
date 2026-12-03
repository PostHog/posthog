import { Text } from '@posthog/quill'

import { useQuillSurface } from 'lib/ui/QuillSurface/quillSurfaceContext'

import type { NotebookComponentRenderProps } from './types'

export function NotebookColumnBoundary({ node }: NotebookComponentRenderProps): JSX.Element {
    const quillSurface = useQuillSurface()
    const content = (
        <>
            <span>{`Unmatched ${node.tagName.replace('End', ' closing')} boundary. `}</span>
            <span>
                Use Markdown source to pair Columns and Column tags. Content is shown at full width until the layout is
                complete.
            </span>
        </>
    )

    return quillSurface ? (
        <Text size="xs" variant="muted" className="m-0" render={<p />}>
            {content}
        </Text>
    ) : (
        <p className="text-muted">{content}</p>
    )
}
