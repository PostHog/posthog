import { useContext, useEffect } from 'react'

import { LemonTag } from '@posthog/lemon-ui'

import { NotebookTitleBadgeContext } from 'lib/components/MarkdownNotebook/componentToolbarExtras'

const tag = (
    <LemonTag type="highlight" size="small" className="shrink-0">
        Notebook filters applied
    </LemonTag>
)

export function NotebookFiltersAppliedTag(): JSX.Element | null {
    const setTitleBadge = useContext(NotebookTitleBadgeContext)
    useEffect(() => {
        setTitleBadge?.(tag)
        return () => setTitleBadge?.(null)
    }, [setTitleBadge])

    return setTitleBadge ? null : tag
}
