import { useActions, useValues } from 'kea'
import { router } from 'kea-router'

import { IconArrowLeft } from '@posthog/icons'
import {
    Button,
    Callout,
    CalloutActions,
    CalloutContent,
    CalloutDescription,
    CalloutIcon,
    Empty,
    EmptyContent,
    EmptyDescription,
    EmptyHeader,
    EmptyTitle,
    Skeleton,
    Tabs,
    TabsContent,
    TabsList,
    TabsTrigger,
    TooltipProvider,
} from '@posthog/quill'

import { LinkPrimitive } from 'lib/lemon-ui/Link'

import { SpaceContextTab } from './context/SpaceContextTab'
import { SpaceOverviewTab } from './overview/SpaceOverviewTab'
import { SpaceReportsTab } from './reports/SpaceReportsTab'
import { SpaceScoutsTab } from './scouts/SpaceScoutsTab'
import { SPACES_LABEL, useSelfDrivingSpacesEnabled } from './selfDrivingSpaces'
import { SpaceHeader } from './SpaceHeader'
import { spaceLogic } from './spaceLogic'
import { captureSpaceTabChanged } from './spacesAnalytics'
import { isSpaceSection, SPACE_SECTION_LABEL, SPACE_SECTIONS, type SpaceId } from './spaceTypes'
import { inboxSpacesUrl, inboxSpaceUrl } from './spaceUrls'
import { SpaceSpecsTab } from './specs/SpaceSpecsTab'

export interface SpacePageProps {
    spaceId: SpaceId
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

    const backLink = (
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
    )

    if (spaceMissing) {
        return (
            <TooltipProvider>
                <div className="mx-auto flex w-full max-w-4xl flex-col gap-4 px-4 py-4" data-quill>
                    {backLink}
                    <Empty className="py-12">
                        <EmptyHeader>
                            <EmptyTitle>Space not found</EmptyTitle>
                            <EmptyDescription>
                                We couldn’t find this space in this project. Check that you have the right project
                                selected.
                            </EmptyDescription>
                        </EmptyHeader>
                        <EmptyContent>
                            <Button
                                variant="outline"
                                nativeButton={false}
                                render={<LinkPrimitive to={inboxSpacesUrl()} />}
                                data-attr="inbox-space-missing-back"
                            >
                                Back to {SPACES_LABEL.toLowerCase()}
                            </Button>
                        </EmptyContent>
                    </Empty>
                </div>
            </TooltipProvider>
        )
    }

    if (spaceUnavailable && !space) {
        const spaceForbidden = spaceErrorStatus === 403
        return (
            <TooltipProvider>
                <div className="mx-auto flex w-full max-w-4xl flex-col gap-4 px-4 py-4" data-quill>
                    {backLink}
                    <Empty className="py-12">
                        <EmptyHeader>
                            <EmptyTitle>
                                {spaceForbidden ? 'You don’t have access to this space' : 'This space didn’t load'}
                            </EmptyTitle>
                            <EmptyDescription>
                                {spaceForbidden
                                    ? 'Ask a project admin if you should be able to view it.'
                                    : 'Check your connection and try again.'}
                            </EmptyDescription>
                        </EmptyHeader>
                        {!spaceForbidden && (
                            <EmptyContent>
                                <Button
                                    variant="outline"
                                    loading={spaceLoading}
                                    onClick={() => loadSpace()}
                                    data-attr="inbox-space-retry"
                                >
                                    Try again
                                </Button>
                            </EmptyContent>
                        )}
                    </Empty>
                </div>
            </TooltipProvider>
        )
    }

    if (spaceResolving || (spaceLoading && !space)) {
        return (
            <TooltipProvider>
                <div
                    className="mx-auto flex w-full max-w-4xl flex-col gap-4 px-4 py-4"
                    data-quill
                    aria-busy="true"
                    aria-label="Loading space"
                >
                    {backLink}
                    <div className="flex flex-col gap-2">
                        <Skeleton className="h-8 w-56 rounded-md" />
                        <Skeleton className="h-4 w-96 max-w-full rounded-md" />
                    </div>
                    <Skeleton className="h-9 w-full rounded-md" />
                    <Skeleton className="h-40 w-full rounded-md" />
                </div>
            </TooltipProvider>
        )
    }

    if (!space) {
        return null
    }

    return (
        <TooltipProvider>
            <div
                className="@container/space-page mx-auto flex w-full max-w-4xl flex-col gap-4 px-4 py-4"
                data-quill
                data-attr="inbox-space-page"
            >
                {backLink}
                <SpaceHeader spaceId={spaceId} />

                {spaceUnavailable && activeSection !== 'overview' && (
                    <Callout tone="destructive" role="alert" data-attr="inbox-space-refresh-error">
                        <CalloutIcon />
                        <CalloutContent>
                            <CalloutDescription>
                                {spaceErrorStatus === 403
                                    ? 'You don’t have access to refresh this space.'
                                    : 'Couldn’t refresh this space. Check your connection and try again.'}
                            </CalloutDescription>
                        </CalloutContent>
                        {spaceErrorStatus !== 403 && (
                            <CalloutActions>
                                <Button
                                    type="button"
                                    variant="outline"
                                    size="sm"
                                    loading={spaceLoading}
                                    onClick={() => loadSpace()}
                                    data-attr="inbox-space-retry"
                                >
                                    Try again
                                </Button>
                            </CalloutActions>
                        )}
                    </Callout>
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
                                <TabsTrigger key={section} value={section} data-attr={`inbox-space-tab-${section}`}>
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
            </div>
        </TooltipProvider>
    )
}
