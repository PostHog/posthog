import { Suspense } from 'react'

import { lazyWithRetry } from 'lib/utils/retryImport'

// The sidebar card ships with every logged-in page and the Today banner with the Today scene, so
// DOMPurify loads only when a broadcast has an html body.
const BroadcastHtml = lazyWithRetry(() =>
    import('./BroadcastHtml').then(({ BroadcastHtml }) => ({ default: BroadcastHtml }))
)

export function LazyBroadcastHtml({ html, className }: { html: string; className?: string }): JSX.Element {
    return (
        <Suspense fallback={null}>
            <BroadcastHtml html={html} className={className} />
        </Suspense>
    )
}
