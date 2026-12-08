import '../ErrorTrackingIssueScene/ErrorTrackingIssueScene.scss'

import clsx from 'clsx'
import { BindLogic, useActions, useValues } from 'kea'
import { router } from 'kea-router'
import posthog from 'posthog-js'
import { useCallback, useEffect, useRef, useState } from 'react'

import { IconChevronDown, IconRewindPlay, IconSparkles, IconX } from '@posthog/icons'
import { LemonButton } from '@posthog/lemon-ui'

import { NotFound } from 'lib/components/NotFound'
import { useFeatureFlag } from 'lib/hooks/useFeatureFlag'
import { useWindowSize } from 'lib/hooks/useWindowSize'
import { Resizer } from 'lib/lemon-ui/Resizer/Resizer'
import { ResizerLogicProps, resizerLogic } from 'lib/lemon-ui/Resizer/resizerLogic'
import {
    Button,
    ButtonGroup,
    DropdownMenu,
    DropdownMenuContent,
    DropdownMenuItem,
    DropdownMenuSeparator,
    DropdownMenuTrigger,
} from 'lib/ui/quill'
import { newInternalTab } from 'lib/utils/newInternalTab'
import { addProductIntentForCrossSell } from 'lib/utils/product-intents'
import { SceneExport } from 'scenes/sceneTypes'
import { urls } from 'scenes/urls'

import { SceneTitleSection } from '~/layout/scenes/components/SceneTitleSection'
import { TodayScenePinButton } from '~/layout/today/TodayScenePinButton'
import { ProductIntentContext, ProductKey } from '~/queries/schema/schema-general'
import { ReplayTabs } from '~/types'

import { useAttachedContext } from 'products/posthog_ai/frontend/api/logics'
import { markScannerHandoffIntent } from 'products/replay_vision/frontend/replay_scanners/scannerHandoffIntent'
import { messageAudienceAccessDisabledReason } from 'products/workflows/frontend/MessageAudience/messageAudience'

import { PostHogSDKIssueBanner } from '../../components/Banners/PostHogSDKIssueBanner'
import { miniBreakdownsLogic } from '../../components/Breakdowns/miniBreakdownsLogic'
import { getEventMarkerColor } from '../../components/EventsTable/EventsTable'
import { ExceptionCard } from '../../components/ExceptionCard'
import { StackTraceActions } from '../../components/ExceptionCard/Tabs/StackTraceTab/StackTraceActions'
import { ManageFingerprintsModal } from '../../components/FingerprintPreview/ManageFingerprintsModal'
import { issueActionsLogic } from '../../components/IssueActions/issueActionsLogic'
import {
    ERROR_TRACKING_ISSUE_SCENE_LOGIC_KEY,
    issueFiltersLogic,
} from '../../components/IssueFilters/issueFiltersLogic'
import { issueListUrlWithTag } from '../../components/IssueQueryOptions/issueQueryOptionsLogic'
import { IssueSeveritySelect } from '../../components/IssueSeveritySelect'
import { IssueStatusButton } from '../../components/IssueStatusButton'
import { IssueTagsButton } from '../../components/IssueTagsButton/IssueTagsButton'
import { ErrorTrackingSetupPrompt } from '../../components/SetupPrompt/SetupPrompt'
import { StyleVariables } from '../../components/StyleVariables'
import { SuppressSimilarIssuesDialog } from '../../components/SuppressSimilarIssues/SuppressSimilarIssuesDialog'
import { useErrorTagRenderer } from '../../hooks/use-error-tag-renderer'
import { getIssueReplayDateRange, getIssueReplayFilterGroup, issueVisionScannerHandoff } from '../../utils'
import { ErrorTrackingIssueSceneLogicProps, errorTrackingIssueSceneLogic } from './errorTrackingIssueSceneLogic'
import { ErrorTrackingIssueSceneMenuBar } from './ErrorTrackingIssueSceneMenuBar'
import { IssueEmailMenu } from './IssueEmailMenu'
import { IssueEmailMenuItems } from './IssueEmailMenuItems'
import { IssueEventsPanel } from './IssueEventsPanel'
import { issueRecordingFilterLogic } from './issueRecordingFilterLogic'
import { IssueSceneStatusSelect } from './IssueSceneStatusSelect'
import { IssueSummary } from './IssueSummary'
import { LinkedReports } from './LinkedReports'
import { ErrorTrackingIssueScenePanel } from './ScenePanel'
import { IssueAssigneeSelect } from './ScenePanel/IssueAssigneeSelect'

export const scene: SceneExport<ErrorTrackingIssueSceneLogicProps> = {
    component: ErrorTrackingIssueScene,
    logic: errorTrackingIssueSceneLogic,
    paramsToProps: ({ params: { id }, searchParams: { fingerprint, timestamp } }) => ({ id, fingerprint, timestamp }),
}

function isDisplayed(element: HTMLElement | null): boolean {
    return !!element && getComputedStyle(element).display !== 'none'
}

export function ErrorTrackingIssueScene(): JSX.Element {
    const {
        issue,
        issueId,
        issueIdValid,
        lastSeen,
        initialEventTimestamp,
        selectedEvent,
        mobileDetailOpen,
        stillSeenAfterResolve,
    } = useValues(errorTrackingIssueSceneLogic)
    const { updateAssignee, updateSeverity, updateStatus, updateName, setMobileDetailOpen } =
        useActions(errorTrackingIssueSceneLogic)
    const { severityUpdateInFlightIds, statusUpdateInFlightIds } = useValues(issueActionsLogic)
    const { isWindowLessThan } = useWindowSize()
    const isMobile = isWindowLessThan('md')
    const hasIssueSplitting = useFeatureFlag('ERROR_TRACKING_ISSUE_SPLITTING')
    const hasSceneMenuBar = useFeatureFlag('SCENE_MENU_BAR')
    const hasIssueTags = useFeatureFlag('ERROR_TRACKING_ISSUE_TAGS')
    const inlineEmailMenuRef = useRef<HTMLDivElement>(null)
    // The overflow menu portals out of the scene container, so a container query cannot hide its email items.
    const [emailInOverflow, setEmailInOverflow] = useState(true)

    // Jump to the session replay list filtered to this issue. Captured so we can measure how often
    // people watch recordings themselves, the baseline the Replay vision cross-sell is weighed against.
    // Named to match the sibling 'viewed recordings from experiment' / 'from feature flag' events, so
    // all three cross-product entry points compare in one breakdown.
    const openRecordings = useCallback((): void => {
        posthog.capture('viewed recordings from error tracking', { issue_id: issueId, ui_source: 'header' })
        newInternalTab(
            urls.replay(ReplayTabs.Home, {
                ...getIssueReplayDateRange(
                    issue?.first_seen,
                    lastSeen,
                    selectedEvent?.timestamp ?? initialEventTimestamp
                ),
                filter_group: getIssueReplayFilterGroup(issueId),
            })
        )
    }, [issueId, issue?.first_seen, lastSeen, selectedEvent?.timestamp, initialEventTimestamp])

    // Prefill a Replay vision scanner scoped to this issue and open the wizard on its review-and-create
    // overview. The overview blocks creation when no recordings match, so a sessionless issue can't
    // launch a scanner that never runs.
    const setUpVisionScanner = useCallback((): void => {
        if (!issue?.name) {
            return
        }
        markScannerHandoffIntent(
            issueVisionScannerHandoff(
                issueId,
                issue.name,
                getIssueReplayDateRange(issue.first_seen, lastSeen, selectedEvent?.timestamp ?? initialEventTimestamp)
            )
        )
        void addProductIntentForCrossSell({
            from: ProductKey.ERROR_TRACKING,
            to: ProductKey.REPLAY_VISION,
            intent_context: ProductIntentContext.ERROR_TRACKING_SCAN_WITH_VISION,
        })
        router.actions.push(urls.replayVisionScannerOverview('new'))
    }, [issueId, issue?.name, issue?.first_seen, lastSeen, selectedEvent?.timestamp, initialEventTimestamp])

    const openIssueListWithTag = useCallback((key: string): void => {
        router.actions.push(issueListUrlWithTag(key))
    }, [])

    useAttachedContext(
        issueIdValid ? [{ type: 'error_tracking_issue', key: issueId, label: issue?.name ?? undefined }] : null
    )

    useEffect(() => {
        if (!issueIdValid) {
            return
        }
        const utmSource = new URLSearchParams(window.location.search).get('utm_source')
        posthog.capture('error_tracking_issue_viewed', {
            issue_id: issueId,
            ...(utmSource ? { utm_source: utmSource } : {}),
        })
    }, [issueId, issueIdValid])

    if (!issueIdValid) {
        return <NotFound object="issue" />
    }

    return (
        <StyleVariables>
            <ErrorTrackingSetupPrompt>
                <BindLogic logic={issueFiltersLogic} props={{ logicKey: ERROR_TRACKING_ISSUE_SCENE_LOGIC_KEY }}>
                    <BindLogic logic={miniBreakdownsLogic} props={{ issueId }}>
                        {issue && (
                            <div className="flex flex-col h-[calc(var(--scene-layout-rect-height))]">
                                <ErrorTrackingIssueSceneMenuBar issue={issue} />
                                <SceneTitleSection
                                    noPadding
                                    canEdit
                                    name={issue.name ?? undefined}
                                    onNameChange={updateName}
                                    nameAction={<TodayScenePinButton />}
                                    description={null}
                                    resourceType={{ type: 'error_tracking' }}
                                    className={clsx(
                                        'pl-4 pr-2 h-[50px] @2xl/main-content:relative top-[0px] [&>.scene-title-section]:py-2',
                                        {
                                            '@max-5xl/main-content:h-auto @max-5xl/main-content:flex-wrap @max-5xl/main-content:gap-y-2 @max-5xl/main-content:py-2 @max-5xl/main-content:[&>div]:basis-full':
                                                hasSceneMenuBar,
                                        },
                                        isMobile
                                            ? '[&>.scene-title-section]:flex-row [&>.scene-title-section]:items-center [&>.scene-title-section>*:last-child]:order-last'
                                            : undefined
                                    )}
                                    actions={
                                        isMobile ? undefined : (
                                            <div className="flex flex-wrap items-center justify-end gap-1">
                                                <ButtonGroup>
                                                    <IssueSceneStatusSelect
                                                        status={issue.status}
                                                        resolvedUntil={issue.resolved_until}
                                                        latestRelease={issue.latest_release}
                                                        stillSeen={stillSeenAfterResolve}
                                                        onChange={updateStatus}
                                                    />
                                                    <IssueSeveritySelect
                                                        severity={issue.severity}
                                                        onChange={updateSeverity}
                                                        loading={severityUpdateInFlightIds.includes(issue.id)}
                                                        size="default"
                                                    />
                                                    <IssueAssigneeSelect
                                                        assignee={issue.assignee}
                                                        onChange={updateAssignee}
                                                        disabled={issue.status != 'active'}
                                                    />
                                                    {hasIssueTags && (
                                                        <IssueTagsButton
                                                            tags={issue.tags}
                                                            onTagClick={openIssueListWithTag}
                                                            surface="issue_page"
                                                            size="default"
                                                        />
                                                    )}
                                                </ButtonGroup>
                                                {issue.name ? (
                                                    <ButtonGroup>
                                                        <Button
                                                            variant="outline"
                                                            onClick={openRecordings}
                                                            data-attr="error-tracking-issue-view-recordings"
                                                        >
                                                            View recordings
                                                            <IconRewindPlay />
                                                        </Button>
                                                        <DropdownMenu
                                                            onOpenChange={(open) => {
                                                                if (open) {
                                                                    setEmailInOverflow(
                                                                        !isDisplayed(inlineEmailMenuRef.current)
                                                                    )
                                                                }
                                                            }}
                                                        >
                                                            <DropdownMenuTrigger
                                                                render={
                                                                    <Button
                                                                        variant="outline"
                                                                        size="icon"
                                                                        aria-label="More options"
                                                                    />
                                                                }
                                                            >
                                                                <IconChevronDown />
                                                            </DropdownMenuTrigger>
                                                            <DropdownMenuContent
                                                                align="end"
                                                                className="w-auto min-w-56"
                                                            >
                                                                <DropdownMenuItem
                                                                    onClick={setUpVisionScanner}
                                                                    data-attr="error-tracking-scan-with-vision"
                                                                >
                                                                    <IconSparkles className="text-ai" />
                                                                    Set up a scanner to watch these
                                                                </DropdownMenuItem>
                                                                {emailInOverflow &&
                                                                    !messageAudienceAccessDisabledReason() && (
                                                                        <>
                                                                            <DropdownMenuSeparator />
                                                                            <IssueEmailMenuItems
                                                                                issueId={issue.id}
                                                                                issueName={issue.name}
                                                                            />
                                                                        </>
                                                                    )}
                                                            </DropdownMenuContent>
                                                        </DropdownMenu>
                                                    </ButtonGroup>
                                                ) : (
                                                    <Button
                                                        variant="outline"
                                                        onClick={openRecordings}
                                                        data-attr="error-tracking-issue-view-recordings"
                                                    >
                                                        View recordings
                                                        <IconRewindPlay />
                                                    </Button>
                                                )}
                                                <IssueEmailMenu
                                                    issueId={issue.id}
                                                    issueName={issue.name}
                                                    collapseWhenNarrow={!!issue.name}
                                                    wrapperRef={inlineEmailMenuRef}
                                                />
                                                <IssueStatusButton
                                                    status={issue.status}
                                                    latestRelease={issue.latest_release}
                                                    onChange={updateStatus}
                                                    loading={statusUpdateInFlightIds.includes(issue.id)}
                                                />
                                            </div>
                                        )
                                    }
                                />

                                {isMobile && (
                                    <div className="flex items-center gap-1.5 px-2 py-1.5 border-b flex-wrap">
                                        <ButtonGroup>
                                            <IssueSceneStatusSelect
                                                status={issue.status}
                                                resolvedUntil={issue.resolved_until}
                                                latestRelease={issue.latest_release}
                                                stillSeen={stillSeenAfterResolve}
                                                onChange={updateStatus}
                                            />
                                            <IssueSeveritySelect
                                                severity={issue.severity}
                                                onChange={updateSeverity}
                                                loading={severityUpdateInFlightIds.includes(issue.id)}
                                                size="default"
                                            />
                                            <IssueAssigneeSelect
                                                assignee={issue.assignee}
                                                onChange={updateAssignee}
                                                disabled={issue.status != 'active'}
                                            />
                                            {hasIssueTags && (
                                                <IssueTagsButton
                                                    tags={issue.tags}
                                                    onTagClick={openIssueListWithTag}
                                                    surface="issue_page"
                                                    size="default"
                                                />
                                            )}
                                        </ButtonGroup>
                                        <IssueEmailMenu issueId={issue.id} issueName={issue.name} />
                                        <IssueStatusButton
                                            status={issue.status}
                                            latestRelease={issue.latest_release}
                                            onChange={updateStatus}
                                            loading={statusUpdateInFlightIds.includes(issue.id)}
                                        />
                                        {!mobileDetailOpen && (
                                            <LemonButton
                                                size="small"
                                                type="secondary"
                                                onClick={() => setMobileDetailOpen(true)}
                                            >
                                                Details
                                            </LemonButton>
                                        )}
                                    </div>
                                )}

                                <ErrorTrackingIssueScenePanel issue={issue} />
                                {hasIssueSplitting && <ManageFingerprintsModal issueId={issueId} />}
                                <SuppressSimilarIssuesDialog />

                                <div className="ErrorTrackingIssue flex flex-grow min-h-0 overflow-hidden">
                                    <div className="relative flex flex-1 h-full w-full min-h-0">
                                        <LeftHandColumn isMobile={isMobile} />
                                        <RightHandColumn
                                            isMobile={isMobile}
                                            isOpen={mobileDetailOpen}
                                            onClose={() => setMobileDetailOpen(false)}
                                        />
                                    </div>
                                </div>
                            </div>
                        )}
                    </BindLogic>
                </BindLogic>
            </ErrorTrackingSetupPrompt>
        </StyleVariables>
    )
}

const RightHandColumn = ({
    isMobile,
    isOpen,
    onClose,
}: {
    isMobile: boolean
    isOpen: boolean
    onClose: () => void
}): JSX.Element | null => {
    const { issue, issueId, exceptionLoading, selectedEvent, initialEvent, summary } =
        useValues(errorTrackingIssueSceneLogic)
    const { setOnlyWithRecording } = useActions(issueRecordingFilterLogic({ issueId }))
    const tagRenderer = useErrorTagRenderer()
    const detailEvent = selectedEvent ?? initialEvent
    const showOnlyWithRecording = useCallback(() => setOnlyWithRecording(true), [setOnlyWithRecording])
    const { exceptionViewMounted } = useActions(errorTrackingIssueSceneLogic)
    const isHidden = isMobile && !isOpen

    useEffect(() => {
        if (!isHidden) {
            exceptionViewMounted()
        }
    }, [isHidden, exceptionViewMounted])

    if (isHidden) {
        return null
    }

    return (
        <div
            className={clsx(
                // No gap between the pane's sections: each one ends in a border, and a gap would show
                // the page behind the pane as a band next to that border.
                'flex flex-col flex-1 min-h-0',
                isMobile ? 'absolute inset-0 z-20 bg-surface-primary' : 'min-w-[375px]'
            )}
        >
            {isMobile && (
                <div className="flex shrink-0 justify-end p-1">
                    <LemonButton icon={<IconX />} size="small" onClick={onClose} aria-label="Close detail" />
                </div>
            )}
            <PostHogSDKIssueBanner event={detailEvent} />
            <IssueSummary />
            <LinkedReports />
            <div className="flex-1 min-h-0 flex flex-col">
                <ExceptionCard
                    issueId={issue?.id ?? 'no-issue'}
                    issueName={issue?.name ?? null}
                    loading={exceptionLoading}
                    event={detailEvent ?? undefined}
                    onShowOnlyWithRecording={showOnlyWithRecording}
                    eventMarkerColor={
                        detailEvent
                            ? getEventMarkerColor(detailEvent.uuid, summary?.first_event_uuid, summary?.last_event_uuid)
                            : undefined
                    }
                    label={tagRenderer(detailEvent)}
                    renderStackTraceActions={() => {
                        return issue ? <StackTraceActions issue={issue} /> : null
                    }}
                />
            </div>
        </div>
    )
}

const LeftHandColumn = ({ isMobile }: { isMobile: boolean }): JSX.Element => {
    const ref = useRef<HTMLDivElement>(null)
    const resizerLogicProps: ResizerLogicProps = {
        containerRef: ref,
        logicKey: 'error-tracking-issue',
        persistent: true,
        placement: 'right',
        persistPrefix: 'error-tracking-issue-view-columns-ratio',
    }
    const { desiredSize } = useValues(resizerLogic(resizerLogicProps))

    return (
        <div
            ref={ref}
            // eslint-disable-next-line react/forbid-dom-props
            style={
                isMobile
                    ? undefined
                    : {
                          width: desiredSize ?? '40%',
                          minWidth: 320,
                      }
            }
            className={clsx('flex flex-col h-full relative bg-surface-primary', isMobile && 'flex-1 max-w-full')}
        >
            <IssueEventsPanel />

            {!isMobile && <Resizer {...resizerLogicProps} />}
        </div>
    )
}
