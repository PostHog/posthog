import { useValues } from 'kea'
import { router } from 'kea-router'

import { IconPlus } from '@posthog/icons'
import { LemonButton, LemonTabs } from '@posthog/lemon-ui'
import { Button, Tabs, TabsList, TabsTrigger } from '@posthog/quill'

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
    const activeTab = searchParams.tab === 'widgets' ? 'widgets' : 'notebooks'
    const tabs = [
        { key: 'notebooks', label: 'Notebooks', link: urls.notebooks(), content: <NotebooksTable /> },
        {
            key: 'widgets',
            label: 'Reusable widgets',
            link: `${urls.notebooks()}?tab=widgets`,
            content: <ReusableWidgetCatalog />,
        },
    ]

    return (
        <SceneContent>
            <SceneTitleSection
                name="Notebooks"
                resourceType={{
                    type: 'notebook',
                }}
                actions={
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
                                    <IconPlus />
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
                }
            />
            {todayRailNav ? (
                <div className="flex flex-col gap-4" data-quill>
                    <Tabs
                        value={activeTab}
                        onValueChange={(key: string) => {
                            const tab = tabs.find((candidate) => candidate.key === key)
                            if (tab) {
                                router.actions.push(tab.link)
                            }
                        }}
                    >
                        <div className="border-b border-border">
                            <TabsList variant="line" aria-label="Notebooks sections">
                                {tabs.map((tab) => (
                                    <TabsTrigger key={tab.key} value={tab.key}>
                                        {tab.label}
                                    </TabsTrigger>
                                ))}
                            </TabsList>
                        </div>
                    </Tabs>
                    {tabs.find((tab) => tab.key === activeTab)?.content}
                </div>
            ) : (
                <LemonTabs activeKey={activeTab} sceneInset tabs={tabs} />
            )}
        </SceneContent>
    )
}
