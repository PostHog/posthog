import { useActions, useValues } from 'kea'
import { router } from 'kea-router'

import { IconArrowLeft } from '@posthog/icons'
import { Button, Tabs, TabsContent, TabsList, TabsTrigger, TooltipProvider } from '@posthog/quill'

import { LinkPrimitive } from 'lib/lemon-ui/Link'

import { SPACES_LABEL } from '../inbox/types'
import { SpaceContextTab } from './context/SpaceContextTab'
import { SpaceOverviewTab } from './overview/SpaceOverviewTab'
import { SpaceReportsTab } from './reports/SpaceReportsTab'
import { SpaceScoutsTab } from './scouts/SpaceScoutsTab'
import { useSelfDrivingSpacesEnabled } from './selfDrivingSpaces'
import { SpaceHeader } from './SpaceHeader'
import { spaceLogic } from './spaceLogic'
import { SpacePageRefreshError } from './SpacePageRefreshError'
import { SPACE_PAGE_LOADING_CONTAINER_PROPS, SpacePageSkeleton } from './SpacePageSkeleton'
import { SpacePageUnavailable } from './SpacePageUnavailable'
import { captureSpaceTabChanged } from './spacesAnalytics'
import { isSpaceSection, SPACE_SECTION_LABEL, SPACE_SECTIONS, type SpaceId } from './spaceTypes'
import { inboxSpacesUrl, inboxSpaceUrl } from './spaceUrls'
import { SpaceSpecsTab } from './specs/SpaceSpecsTab'

export interface SpacePageProps {
    spaceId: SpaceId
}

type SpacePageState = 'unavailable' | 'loading' | 'empty' | 'ready'

const SPACE_PAGE_CONTAINER_PROPS: Record<
    Exclude<SpacePageState, 'empty'>,
    { className: string; 'aria-busy'?: 'true'; 'aria-label'?: string; 'data-attr'?: string }
> = {
    unavailable: { className: 'mx-auto flex w-full max-w-4xl flex-col gap-4 px-4 py-4' },
    loading: SPACE_PAGE_LOADING_CONTAINER_PROPS,
    ready: {
        className: '@container/space-page mx-auto flex w-full max-w-4xl flex-col gap-4 px-4 py-4',
        'data-attr': 'inbox-space-page',
    },
}

function resolveSpacePageState(params: {
    hasSpace: boolean
    spaceMissing: boolean
    spaceUnavailable: boolean
    spaceResolving: boolean
    spaceLoading: boolean
}): SpacePageState {
    if (params.spaceMissing || (params.spaceUnavailable && !params.hasSpace)) {
        return 'unavailable'
    }
    if (params.spaceResolving || (params.spaceLoading && !params.hasSpace)) {
        return 'loading'
    }
    return params.hasSpace ? 'ready' : 'empty'
}

export function SpacePage({ spaceId }: SpacePageProps): JSX.Element | null {
    const spacesEnabled = useSelfDrivingSpacesEnabled()
    const logic = spaceLogic({ spaceId })
    const { space, spaceLoading, spaceResolving, spaceUnavailable, spaceErrorStatus, spaceMissing, activeSection } =
        useValues(logic)
    const { loadSpace } = useActions(logic)

    if (!spacesEnabled) {
        return null
    }

    const pageState = resolveSpacePageState({
        hasSpace: Boolean(space),
        spaceMissing,
        spaceUnavailable,
        spaceResolving,
        spaceLoading,
    })

    if (pageState === 'empty') {
        return null
    }

    const showRefreshError = spaceUnavailable && activeSection !== 'overview'

    return (
        <TooltipProvider>
            <div data-quill {...SPACE_PAGE_CONTAINER_PROPS[pageState]}>
                <div>
                    <Button
                        variant="default"
                        size="sm"
                        nativeButton={false}
                        render={<LinkPrimitive to={inboxSpacesUrl()} />}
                        data-attr="inbox-space-back"
                    >
                        <IconArrowLeft />
                        {SPACES_LABEL}
                    </Button>
                </div>

                {pageState === 'unavailable' ? (
                    <SpacePageUnavailable
                        missing={spaceMissing}
                        forbidden={spaceErrorStatus === 403}
                        loading={spaceLoading}
                        onRetry={() => loadSpace()}
                    />
                ) : pageState === 'loading' ? (
                    <SpacePageSkeleton />
                ) : (
                    <>
                        <SpaceHeader spaceId={spaceId} />

                        {showRefreshError && (
                            <SpacePageRefreshError
                                forbidden={spaceErrorStatus === 403}
                                loading={spaceLoading}
                                onRetry={() => loadSpace()}
                            />
                        )}

                        <Tabs
                            value={activeSection}
                            onValueChange={(nextValue: string) => {
                                if (!isSpaceSection(nextValue) || nextValue === activeSection) {
                                    return
                                }
                                captureSpaceTabChanged(spaceId, activeSection, nextValue)
                                router.actions.push(
                                    inboxSpaceUrl(spaceId, nextValue),
                                    router.values.searchParams,
                                    router.values.hashParams
                                )
                            }}
                            data-attr="inbox-space-tabs"
                        >
                            <div className="border-b border-border">
                                <TabsList
                                    variant="line"
                                    aria-label="Space sections"
                                    className="w-full justify-start overflow-x-auto"
                                >
                                    {SPACE_SECTIONS.map((section) => (
                                        <TabsTrigger
                                            key={section}
                                            value={section}
                                            data-attr={`inbox-space-tab-${section}`}
                                        >
                                            {SPACE_SECTION_LABEL[section]}
                                        </TabsTrigger>
                                    ))}
                                </TabsList>
                            </div>
                            <TabsContent value="overview" className="pt-4">
                                <SpaceOverviewTab spaceId={spaceId} />
                            </TabsContent>
                            <TabsContent value="reports" className="pt-4">
                                <SpaceReportsTab spaceId={spaceId} />
                            </TabsContent>
                            <TabsContent value="scouts" className="pt-4">
                                <SpaceScoutsTab spaceId={spaceId} />
                            </TabsContent>
                            <TabsContent value="specs" className="pt-4">
                                <SpaceSpecsTab spaceId={spaceId} />
                            </TabsContent>
                            <TabsContent value="context" className="pt-4">
                                <SpaceContextTab spaceId={spaceId} />
                            </TabsContent>
                        </Tabs>
                    </>
                )}
            </div>
        </TooltipProvider>
    )
}
