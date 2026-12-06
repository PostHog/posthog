import { BindLogic, useActions, useValues } from 'kea'
import { router } from 'kea-router'

import { IconApps, IconOpenSidebar } from '@posthog/icons'
import { LemonButton, LemonTag } from '@posthog/lemon-ui'

import { UserActivityIndicator } from 'lib/components/UserActivityIndicator/UserActivityIndicator'
import { FEATURE_FLAGS } from 'lib/constants'
import { featureFlagLogic } from 'lib/logic/featureFlagLogic'
import { cn } from 'lib/utils/css-classes'
import { urls } from 'scenes/urls'

import { SceneBreadcrumbBackButton } from '~/layout/scenes/components/SceneBreadcrumbs'

import { notebookLogic } from './Notebook/notebookLogic'
import {
    NotebookExpandButton,
    NotebookJupyterModeButton,
    NotebookKernelInfoButton,
    NotebookPresence,
    NotebookSyncInfo,
    NotebookVariablesButton,
} from './Notebook/NotebookMeta'
import { NotebookRunAllButton } from './Notebook/NotebookRunAllButton'
import { NotebookMenu } from './NotebookMenu'
import { notebookPanelLogic } from './NotebookPanel/notebookPanelLogic'
import { NotebookTarget } from './types'

interface NotebookSceneToolbarProps {
    shortId: string
    toolbarContainerRef: (element: HTMLDivElement | null) => void
    onBeforeShowKernelInfo: () => void
}

function NotebookAppEntry({ shortId }: { shortId: string }): JSX.Element | null {
    const logic = notebookLogic({ shortId, target: NotebookTarget.Scene })
    const { notebook, canEditNotebook, isLocalOnly } = useValues(logic)
    const { saveNotebookNow } = useActions(logic)
    if (!notebook || !canEditNotebook || notebook.is_template || isLocalOnly) {
        return null
    }

    return (
        <LemonButton
            size="small"
            type="secondary"
            icon={<IconApps />}
            data-attr="notebook-header-app-builder"
            onClick={() => {
                saveNotebookNow()
                router.actions.push(urls.notebook(shortId), { view: 'builder' })
            }}
        >
            {notebook.app_draft || notebook.app_published ? 'App builder' : 'Create app'}
        </LemonButton>
    )
}

export function NotebookSceneToolbar({
    shortId,
    toolbarContainerRef,
    onBeforeShowKernelInfo,
}: NotebookSceneToolbarProps): JSX.Element {
    const { notebook } = useValues(notebookLogic({ shortId, target: NotebookTarget.Scene }))
    const { selectNotebook } = useActions(notebookPanelLogic)
    const { featureFlags } = useValues(featureFlagLogic)
    const { searchParams } = useValues(router)
    const sceneMenuBarEnabled = !!featureFlags[FEATURE_FLAGS.SCENE_MENU_BAR]
    const isTemplate = notebook?.is_template

    return (
        <div className={cn('flex flex-wrap gap-2 items-center justify-between', sceneMenuBarEnabled && 'mt-2')}>
            <div className="flex gap-2 items-center">
                <SceneBreadcrumbBackButton />
                {isTemplate && <LemonTag type="highlight">TEMPLATE</LemonTag>}
                <UserActivityIndicator at={notebook?.last_modified_at} by={notebook?.last_modified_by} />
                {featureFlags[FEATURE_FLAGS.NOTEBOOK_APP_BUILDER] && searchParams.view !== 'builder' && (
                    <NotebookAppEntry shortId={shortId} />
                )}
                <BindLogic logic={notebookLogic} props={{ shortId: shortId, target: NotebookTarget.Scene }}>
                    <NotebookVariablesButton type="tertiary" size="small" />
                    <NotebookRunAllButton type="tertiary" size="small" />
                </BindLogic>
            </div>

            <div className="flex flex-wrap gap-2 items-center justify-end ml-auto">
                <div ref={toolbarContainerRef} className="shrink-0 empty:hidden" />
                <NotebookSyncInfo shortId={shortId} />
                <NotebookPresence shortId={shortId} />

                {!sceneMenuBarEnabled && <NotebookMenu shortId={shortId} />}

                {!sceneMenuBarEnabled && (
                    <BindLogic logic={notebookLogic} props={{ shortId: shortId, target: NotebookTarget.Scene }}>
                        <NotebookKernelInfoButton
                            type="secondary"
                            size="small"
                            onBeforeShowKernelInfo={onBeforeShowKernelInfo}
                        />
                    </BindLogic>
                )}
                {!sceneMenuBarEnabled && (
                    <BindLogic logic={notebookLogic} props={{ shortId: shortId, target: NotebookTarget.Scene }}>
                        <NotebookJupyterModeButton type="secondary" size="small" />
                    </BindLogic>
                )}
                {!sceneMenuBarEnabled && <NotebookExpandButton type="secondary" size="small" inPanel={false} />}
                {!sceneMenuBarEnabled && (
                    <LemonButton
                        type="secondary"
                        size="small"
                        onClick={() => {
                            selectNotebook(shortId)
                        }}
                        tooltip={
                            <>
                                Opens the notebook in a context panel, that can be accessed from anywhere in the PostHog
                                app. This is great for dragging and dropping elements like insights, recordings or even
                                feature flags into your active notebook.
                            </>
                        }
                        aria-label="Open in context panel"
                        sideIcon={<IconOpenSidebar />}
                    >
                        <span className="hidden lg:inline">Open in context panel</span>
                    </LemonButton>
                )}
            </div>
        </div>
    )
}
