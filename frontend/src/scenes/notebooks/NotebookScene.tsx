import { BindLogic, useActions, useValues } from 'kea'
import { router } from 'kea-router'
import { useEffect, useState } from 'react'

import { IconOpenSidebar } from '@posthog/icons'
import { LemonButton } from '@posthog/lemon-ui'

import { AccessDenied } from 'lib/components/AccessDenied'
import { NotFound } from 'lib/components/NotFound'
import { JSONContent } from 'lib/components/RichContentEditor/types'
import { FEATURE_FLAGS } from 'lib/constants'
import { useFileSystemLogView } from 'lib/hooks/useFileSystemLogView'
import { featureFlagLogic } from 'lib/logic/featureFlagLogic'
import { SceneExport } from 'scenes/sceneTypes'

import { SceneTitleSection } from '~/layout/scenes/components/SceneTitleSection'
import { TodayFileScenePinButton } from '~/layout/today/TodayFileScenePinButton'
import { todayShellLogic } from '~/layout/today/todayShellLogic'

import { NotebookAppScene } from 'products/notebooks/frontend/AppBuilder/NotebookAppScene'

import { Notebook } from './Notebook/Notebook'
import { NotebookLoadingState } from './Notebook/NotebookLoadingState'
import { notebookLogic } from './Notebook/notebookLogic'
import { NotebookRunAllBanner } from './Notebook/NotebookRunAllBanner'
import { NotebookShareModal } from './Notebook/NotebookShareModal'
import { notebookPanelLogic } from './NotebookPanel/notebookPanelLogic'
import { NotebookSceneLogicProps, notebookSceneLogic } from './notebookSceneLogic'
import { NotebookSceneMenuBar } from './NotebookSceneMenuBar'
import { NotebookSceneToolbar } from './NotebookSceneToolbar'
import { QuillNotebookOpenInPanel } from './QuillNotebookOpenInPanel'
import { QuillNotebookSceneToolbar } from './QuillNotebookSceneToolbar'
import { NotebookTarget } from './types'

interface NotebookSceneProps {
    shortId?: string
}

export const scene: SceneExport<NotebookSceneLogicProps> = {
    component: NotebookScene,
    logic: notebookSceneLogic,
    paramsToProps: ({ params: { shortId } }: { params: NotebookSceneProps }) => ({
        shortId: shortId || 'missing',
    }),
}

export function NotebookScene(): JSX.Element {
    const [collapsedToolbarContainer, setCollapsedToolbarContainer] = useState<HTMLDivElement | null>(null)
    const { notebookId, loading } = useValues(notebookSceneLogic)
    const { createNotebook } = useActions(notebookSceneLogic)
    const { notebook, accessDeniedToNotebook } = useValues(
        notebookLogic({ shortId: notebookId, target: NotebookTarget.Scene })
    )
    const { closeSidePanel } = useActions(notebookPanelLogic)
    const { selectedNotebook, visibility } = useValues(notebookPanelLogic)
    const [isMarkdownSourceOpen, setIsMarkdownSourceOpen] = useState(false)
    const { featureFlags } = useValues(featureFlagLogic)
    const { searchParams } = useValues(router)
    const { todayRailEnabled } = useValues(todayShellLogic)

    useEffect(() => {
        if (notebookId === 'new') {
            // NOTE: We don't do this in the logic afterMount as the logic can get cached by the router
            let content: JSONContent[] | undefined
            let title: string | undefined

            const searchParams = new URLSearchParams(router.values.location.search)
            const contentParam = searchParams.get('notebook')
            if (contentParam) {
                try {
                    const decoded = decodeURIComponent(contentParam)
                    const parsedNotebook = JSON.parse(decoded)
                    content = parsedNotebook['body'] as JSONContent[]
                    title = parsedNotebook['title'] as string
                } catch (error) {
                    console.error('Failed to parse content query parameter:', error)
                }
            }

            createNotebook(NotebookTarget.Scene, title, content)
        }
        // oxlint-disable-next-line exhaustive-deps
    }, [notebookId])

    useEffect(() => {
        setIsMarkdownSourceOpen(false)
    }, [notebookId])

    useFileSystemLogView({
        type: 'notebook',
        ref: notebook?.short_id,
        enabled: Boolean(notebook?.short_id && notebookId !== 'new' && !loading),
    })

    if (accessDeniedToNotebook) {
        return <AccessDenied object="notebook" />
    }

    if (!notebook && !loading) {
        return <NotFound object="notebook" />
    }

    if (visibility === 'visible' && selectedNotebook === notebookId) {
        if (todayRailEnabled) {
            return <QuillNotebookOpenInPanel onOpenHere={() => closeSidePanel()} />
        }
        return (
            <div className="flex flex-col justify-center items-center h-full text-secondary mx-10 flex-1">
                <h2 className="text-secondary">
                    This Notebook is open in the side panel <IconOpenSidebar />
                </h2>

                <p>
                    You can navigate around PostHog and <b>drag and drop</b> thing into it. Or you can close the sidebar
                    and it will be full screen here instead.
                </p>

                <LemonButton type="secondary" onClick={() => closeSidePanel()}>
                    Open it here instead
                </LemonButton>
            </div>
        )
    }

    const isTemplate = notebook?.is_template

    if (notebookId === 'new') {
        return <NotebookLoadingState />
    }

    if (featureFlags[FEATURE_FLAGS.NOTEBOOK_APP_BUILDER] && searchParams.view === 'app') {
        return <NotebookAppScene shortId={notebookId}>{null}</NotebookAppScene>
    }

    return (
        <>
            <NotebookSceneMenuBar shortId={notebookId} />
            {/* Under the Today layout the title row carries the breadcrumbs, as on every other scene. */}
            {todayRailEnabled && (
                <SceneTitleSection
                    name={notebook?.title || 'Unnamed'}
                    isLoading={!notebook}
                    resourceType={{ type: 'notebook' }}
                    nameAction={<TodayFileScenePinButton pane="analytics" dataAttrKey="notebook" />}
                />
            )}
            {todayRailEnabled ? (
                <QuillNotebookSceneToolbar shortId={notebookId} toolbarContainerRef={setCollapsedToolbarContainer} />
            ) : (
                <NotebookSceneToolbar
                    shortId={notebookId}
                    toolbarContainerRef={setCollapsedToolbarContainer}
                    onBeforeShowKernelInfo={() => setIsMarkdownSourceOpen(false)}
                />
            )}

            <BindLogic logic={notebookLogic} props={{ shortId: notebookId, target: NotebookTarget.Scene }}>
                <NotebookRunAllBanner shortId={notebookId} />
            </BindLogic>

            <NotebookAppScene shortId={notebookId}>
                <Notebook
                    collapsedToolbarContainer={collapsedToolbarContainer}
                    key={notebookId}
                    shortId={notebookId}
                    editable={!isTemplate}
                    markdownSourceOpen={isMarkdownSourceOpen}
                    onMarkdownSourceOpenChange={setIsMarkdownSourceOpen}
                />
            </NotebookAppScene>
            <NotebookShareModal shortId={notebookId} />
        </>
    )
}
