import { BindLogic, useValues } from 'kea'
import { router } from 'kea-router'
import { ReactNode, Suspense, useEffect } from 'react'

import { Spinner } from '@posthog/lemon-ui'
import { Spinner as QuillSpinner } from '@posthog/quill'

import { parseMarkdownNotebook } from 'lib/components/MarkdownNotebook/markdown'
import { FEATURE_FLAGS } from 'lib/constants'
import { useFeatureFlag } from 'lib/hooks/useFeatureFlag'
import { featureFlagLogic } from 'lib/logic/featureFlagLogic'
import { QuillSurfaceContext } from 'lib/ui/QuillSurface/quillSurfaceContext'
import { lazyWithRetry } from 'lib/utils/retryImport'
import { notebookLogic } from 'scenes/notebooks/Notebook/notebookLogic'

import { NotebookAppAgentIntegration } from './NotebookAppAgentIntegration'

const PublishedNotebookApp = lazyWithRetry(() => import('./PublishedNotebookApp'))

const NotebookAppBuilder = lazyWithRetry(() =>
    import('./NotebookAppBuilder').then(({ NotebookAppBuilder }) => ({ default: NotebookAppBuilder }))
)

export function NotebookAppScene({ shortId, children }: { shortId: string; children: ReactNode }): JSX.Element {
    const { featureFlags } = useValues(featureFlagLogic)
    return (
        <BindLogic logic={notebookLogic} props={{ shortId }}>
            {featureFlags[FEATURE_FLAGS.NOTEBOOK_APP_BUILDER] ? (
                <NotebookAppSceneEnabled shortId={shortId}>{children}</NotebookAppSceneEnabled>
            ) : (
                children
            )}
        </BindLogic>
    )
}

function NotebookAppSceneEnabled({ shortId, children }: { shortId: string; children: ReactNode }): JSX.Element {
    const { searchParams, hashParams } = useValues(router)
    const { canEditNotebook, isTemplate, markdownEditorValue } = useValues(notebookLogic({ shortId }))
    const todayRailNav = useFeatureFlag('TODAY_RAIL_NAV')
    const view =
        searchParams.view === 'builder' && canEditNotebook && !isTemplate
            ? 'builder'
            : searchParams.view === 'app'
              ? 'app'
              : 'notebook'
    useEffect(() => {
        if (view !== 'notebook' || typeof hashParams.node !== 'string') {
            return
        }
        const source = parseMarkdownNotebook(markdownEditorValue).nodes.find(
            (node) =>
                node.id === hashParams.node || (node.type === 'component' && node.props.nodeId === hashParams.node)
        )
        const selector = `.Notebook [data-markdown-notebook-node-id="${CSS.escape(source?.id ?? hashParams.node)}"]`
        const focusSource = (): boolean => {
            const element = document.querySelector<HTMLElement>(selector)
            if (!element) {
                return false
            }
            element.scrollIntoView({ block: 'center' })
            element.tabIndex = -1
            element.focus({ preventScroll: true })
            return true
        }
        if (focusSource()) {
            return
        }
        const observer = new MutationObserver(() => {
            if (focusSource()) {
                observer.disconnect()
            }
        })
        observer.observe(document.body, { childList: true, subtree: true })
        return () => observer.disconnect()
    }, [view, hashParams.node, markdownEditorValue])
    return (
        <>
            {view !== 'app' && <NotebookAppAgentIntegration shortId={shortId} />}
            {view === 'notebook' ? (
                children
            ) : (
                <QuillSurfaceContext.Provider value={todayRailNav}>
                    <Suspense fallback={todayRailNav ? <QuillSpinner data-quill /> : <Spinner />}>
                        {view === 'app' ? (
                            <PublishedNotebookApp
                                key={JSON.stringify([shortId, hashParams.appView?.tab, hashParams.appView?.inputs])}
                                shortId={shortId}
                                initialInputs={hashParams.appView?.inputs}
                                initialTab={hashParams.appView?.tab}
                            />
                        ) : (
                            <NotebookAppBuilder shortId={shortId} />
                        )}
                    </Suspense>
                </QuillSurfaceContext.Provider>
            )}
        </>
    )
}
