import { useActions, useValues } from 'kea'
import { router } from 'kea-router'
import posthog from 'posthog-js'

import { LemonButton, LemonTabs } from '@posthog/lemon-ui'
import { Button } from '@posthog/quill'

import { AccessControlAction } from 'lib/components/AccessControlAction'
import { Shortcut } from 'lib/components/Shortcuts/Shortcut'
import { keyBinds } from 'lib/components/Shortcuts/shortcuts'
import { useFeatureFlag } from 'lib/hooks/useFeatureFlag'
import { LinkPrimitive } from 'lib/lemon-ui/Link'
import { notebooksTableLogic } from 'scenes/notebooks/NotebooksTable/notebooksTableLogic'
import { Scene, SceneExport } from 'scenes/sceneTypes'
import { urls } from 'scenes/urls'

import { SceneContent } from '~/layout/scenes/components/SceneContent'
import { SceneTitleSection } from '~/layout/scenes/components/SceneTitleSection'
import { ProductKey } from '~/queries/schema/schema-general'
import { AccessControlLevel, AccessControlResourceType } from '~/types'

import { notebookAppCreationLogic } from 'products/notebooks/frontend/AppBuilder/notebookAppCreationLogic'
import { NotebookAppTemplateModal } from 'products/notebooks/frontend/AppBuilder/NotebookAppTemplateModal'
import { notebooksEmptyState } from 'products/notebooks/frontend/emptyState/notebooksEmptyState'
import { ReusableWidgetCatalog } from 'products/notebooks/frontend/ReusableWidgetCatalog/ReusableWidgetCatalog'

import { NotebooksTable } from './NotebooksTable/NotebooksTable'

export const scene: SceneExport = {
    component: NotebooksScene,
    logic: notebooksTableLogic,
    productKey: ProductKey.NOTEBOOKS,
    emptyState: notebooksEmptyState,
}

export function NotebooksScene(): JSX.Element {
    const { searchParams } = useValues(router)
    const todayRailNav = useFeatureFlag('TODAY_RAIL_NAV')
    const appBuilder = useFeatureFlag('NOTEBOOK_APP_BUILDER')
    const creationLogic = notebookAppCreationLogic()
    const { createdNotebookLoading, error, templateModalOpen } = useValues(creationLogic)
    const { createApp, showTemplateModal, hideTemplateModal } = useActions(creationLogic)
    const openTemplateModal = (): void => {
        showTemplateModal()
        posthog.capture('notebook app creation started')
    }
    const activeTab = searchParams.tab === 'widgets' ? 'widgets' : 'notebooks'

    return (
        <SceneContent>
            {appBuilder && templateModalOpen && (
                <NotebookAppTemplateModal
                    cells={[]}
                    emptyApp
                    showBlankSlate
                    saving={createdNotebookLoading}
                    error={error}
                    onClose={hideTemplateModal}
                    onBlankSlate={() => createApp(null)}
                    onAnalysisSubmit={async (sources) => {
                        await creationLogic.asyncActions.createApp(sources)
                        return creationLogic.values.error
                    }}
                    onSubmit={async (sources) => {
                        await creationLogic.asyncActions.createApp(sources)
                        return creationLogic.values.error
                    }}
                />
            )}
            <SceneTitleSection
                name="Notebooks"
                resourceType={{
                    type: 'notebook',
                }}
                actions={
                    <>
                        {appBuilder && (
                            <AccessControlAction
                                resourceType={AccessControlResourceType.Notebook}
                                minAccessLevel={AccessControlLevel.Editor}
                            >
                                {todayRailNav ? (
                                    <Button data-attr="new-notebook-app" onClick={openTemplateModal}>
                                        Build an app
                                    </Button>
                                ) : (
                                    <LemonButton
                                        type="secondary"
                                        data-attr="new-notebook-app"
                                        size="small"
                                        onClick={openTemplateModal}
                                    >
                                        Build an app
                                    </LemonButton>
                                )}
                            </AccessControlAction>
                        )}
                        <AccessControlAction
                            resourceType={AccessControlResourceType.Notebook}
                            minAccessLevel={AccessControlLevel.Editor}
                        >
                            <Shortcut
                                name="NewNotebook"
                                keybind={[keyBinds.new]}
                                intent="New notebook"
                                interaction="click"
                                scope={Scene.Notebooks}
                            >
                                {todayRailNav ? (
                                    <Button
                                        data-attr="new-notebook"
                                        render={<LinkPrimitive to={urls.notebook('new')} />}
                                        variant="primary"
                                        tooltip="New notebook"
                                    >
                                        New notebook
                                    </Button>
                                ) : (
                                    <LemonButton
                                        size="small"
                                        data-attr="new-notebook"
                                        to={urls.notebook('new')}
                                        type="primary"
                                        tooltip="New notebook"
                                    >
                                        New notebook
                                    </LemonButton>
                                )}
                            </Shortcut>
                        </AccessControlAction>
                    </>
                }
            />
            <LemonTabs
                activeKey={activeTab}
                sceneInset
                tabs={[
                    {
                        key: 'notebooks',
                        label: 'Notebooks',
                        link: urls.notebooks(),
                        content: <NotebooksTable />,
                    },
                    {
                        key: 'widgets',
                        label: 'Reusable widgets',
                        link: `${urls.notebooks()}?tab=widgets`,
                        content: <ReusableWidgetCatalog />,
                    },
                ]}
            />
        </SceneContent>
    )
}
