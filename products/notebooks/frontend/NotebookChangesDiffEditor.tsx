import { ReactNode, Suspense } from 'react'

import { lazyWithRetry } from 'lib/utils/retryImport'

const MonacoDiffEditor = lazyWithRetry(() => import('lib/components/MonacoDiffEditor'))

export function NotebookChangesDiffEditor({
    original,
    modified,
    fallback,
}: {
    original: string
    modified: string
    fallback: ReactNode
}): JSX.Element {
    return (
        <Suspense fallback={fallback}>
            <MonacoDiffEditor
                original={original}
                modified={modified}
                language="markdown"
                options={{
                    renderSideBySide: false,
                    renderOverviewRuler: false,
                    renderGutterMenu: false,
                    scrollBeyondLastLine: false,
                    automaticLayout: true,
                    wordWrap: 'on',
                    diffWordWrap: 'on',
                    minimap: { enabled: false },
                    hideUnchangedRegions: {
                        enabled: true,
                        contextLineCount: 3,
                        minimumLineCount: 3,
                        revealLineCount: 20,
                    },
                }}
            />
        </Suspense>
    )
}
