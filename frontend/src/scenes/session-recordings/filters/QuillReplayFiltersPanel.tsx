import { useActions, useMountedLogic, useValues } from 'kea'

import { Badge, CredenzaBody, Tabs, TabsContent, TabsList, TabsTrigger } from '@posthog/quill'

import { actionsModel } from '~/models/actionsModel'
import { cohortsModel } from '~/models/cohortsModel'
import { groupsModel } from '~/models/groupsModel'

import { playlistFiltersLogic } from '../playlist/playlistFiltersLogic'
import { QuillFilterTemplates } from '../templates/QuillFilterTemplates'
import { QuillReplayFiltersFooter } from './QuillReplayFiltersFooter'
import { QuillReplayFiltersTab } from './QuillReplayFiltersTab'
import { QuillSavedFilters } from './QuillSavedFilters'
import { ReplayUniversalFiltersEmbedProps } from './RecordingsUniversalFiltersEmbed'
import { sessionRecordingSavedFiltersLogic } from './sessionRecordingSavedFiltersLogic'

const TABS = ['filters', 'saved', 'templates'] as const
type FilterTab = (typeof TABS)[number]

export function QuillReplayFiltersPanel(props: ReplayUniversalFiltersEmbedProps): JSX.Element {
    useMountedLogic(cohortsModel)
    useMountedLogic(actionsModel)
    useMountedLogic(groupsModel)

    const { activeFilterTab } = useValues(playlistFiltersLogic)
    const { setActiveFilterTab } = useActions(playlistFiltersLogic)
    const { savedFilters } = useValues(sessionRecordingSavedFiltersLogic)
    const savedCount = savedFilters.results?.length ?? 0
    const tab: FilterTab = TABS.includes(activeFilterTab as FilterTab) ? (activeFilterTab as FilterTab) : 'filters'

    return (
        // One item in the dialog's body row: the tab bar stays put while the body under it scrolls.
        <Tabs
            className="flex min-h-0 flex-1 flex-col"
            value={tab}
            onValueChange={(value) => setActiveFilterTab(value as FilterTab)}
        >
            <div className="border-b px-1.5 md:-mt-2">
                <TabsList variant="line">
                    <TabsTrigger value="filters" data-attr="session-recordings-filters-tab">
                        Filters
                    </TabsTrigger>
                    <TabsTrigger value="saved" data-attr="session-recordings-saved-tab">
                        Saved filters
                        {savedCount > 0 && <Badge>{savedCount}</Badge>}
                    </TabsTrigger>
                    <TabsTrigger value="templates" data-attr="session-recordings-templates-tab">
                        Templates
                    </TabsTrigger>
                </TabsList>
            </div>
            <CredenzaBody className="min-h-0 flex-1">
                <TabsContent value="filters">
                    <QuillReplayFiltersTab {...props} />
                </TabsContent>
                <TabsContent value="saved">
                    <QuillSavedFilters applyFilters={props.applySavedFilter ?? props.setFilters} />
                </TabsContent>
                <TabsContent value="templates">
                    <QuillFilterTemplates
                        source="filters_panel"
                        onApply={(filters) => {
                            props.setFilters(filters)
                            setActiveFilterTab('filters')
                        }}
                    />
                </TabsContent>
            </CredenzaBody>
            {tab === 'filters' && (
                <QuillReplayFiltersFooter
                    filters={props.filters}
                    resetFilters={props.resetFilters}
                    totalFiltersCount={props.totalFiltersCount}
                />
            )}
        </Tabs>
    )
}
