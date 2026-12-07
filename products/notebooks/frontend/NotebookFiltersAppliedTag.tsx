import { useContext, useEffect } from 'react'

import { LemonTag } from '@posthog/lemon-ui'
import { Badge } from '@posthog/quill'

import { NotebookTitleBadgeContext } from 'lib/components/MarkdownNotebook/componentToolbarExtras'
import { useQuillSurface } from 'lib/ui/QuillSurface/quillSurfaceContext'

const tag = (
    <LemonTag type="highlight" size="small" className="shrink-0">
        Notebook filters applied
    </LemonTag>
)

const quillTag = (
    <Badge variant="info" className="shrink-0" data-quill>
        Notebook filters applied
    </Badge>
)

export function NotebookFiltersAppliedTag(): JSX.Element | null {
    const setTitleBadge = useContext(NotebookTitleBadgeContext)
    const badge = useQuillSurface() ? quillTag : tag
    useEffect(() => {
        setTitleBadge?.(badge)
        return () => setTitleBadge?.(null)
    }, [setTitleBadge, badge])

    return setTitleBadge ? null : badge
}
