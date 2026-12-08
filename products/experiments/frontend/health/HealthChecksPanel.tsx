import { useActions, useValues } from 'kea'
import { useEffect, useRef, useState } from 'react'

import { IconChevronLeft } from '@posthog/icons'
import { LemonButton, LemonTag } from '@posthog/lemon-ui'

import { cn } from 'lib/utils/css-classes'
import { pluralize } from 'lib/utils/strings'
import { experimentLogic } from 'scenes/experiments/experimentLogic'

import { groupsModel } from '~/models/groupsModel'
import type { ExperimentExposureQueryResponse } from '~/queries/schema/schema-general'

import type { ExperimentHealthSetupApi } from '../generated/api.schemas'
import type { ExperimentHealthFinding } from './experimentHealthFindingEvents'
import { HealthCheckDetail } from './HealthCheckDetail'
import { HealthCheckList } from './HealthCheckList'
import { HealthChecksCoverageNote } from './HealthChecksCoverageNote'
import { HealthFindingDetail } from './HealthFindingDetail'
import { HealthFindingListItem } from './HealthFindingListItem'
import { HealthIssuePager } from './HealthIssuePager'
import { HealthListCaption } from './HealthListCaption'
import { HealthOverviewDetail } from './HealthOverviewDetail'
import {
    type ExposureChecksState,
    type HealthPanelCheck,
    isHealthCheckOutOfDate,
    listedHealthChecks,
} from './healthPanelChecks'
import { type HealthPanelFinding, healthIssues, healthNotes } from './healthPanelFindings'
import { type HealthPanelSelection, healthFindingKey, resolveHealthPanelSelection } from './healthPanelSelection'
import { HealthSetupDetail } from './HealthSetupDetail'

function reportedFinding({ code, subcode, severity, reason }: HealthPanelFinding): ExperimentHealthFinding {
    return { code, subcode: subcode ?? undefined, severity, reason: reason ?? undefined }
}

export function HealthChecksPanel({
    checks,
    findings,
    checksLoading,
    setup,
    exposures,
    isDraft,
    exposureChecks,
    staleBefore,
    onFindingActedOn,
}: {
    checks: HealthPanelCheck[]
    /** Issues first, as `healthPanelFindings` sorts them. */
    findings: HealthPanelFinding[]
    /** True until the first health answer arrives. Until then the checks and findings are empty. */
    checksLoading: boolean
    setup: ExperimentHealthSetupApi | null
    /** The exposure answer that the exposure checks come from. Null for a draft and before it loads. */
    exposures: ExperimentExposureQueryResponse | null
    isDraft: boolean
    exposureChecks: ExposureChecksState
    staleBefore: string | null
    onFindingActedOn?: () => void
}): JSX.Element {
    const [pickedSelection, setPickedSelection] = useState<HealthPanelSelection | null>(null)
    // A narrow container shows the list or the detail, not both. Wide containers ignore this.
    const [isDetailOpenWhenNarrow, setIsDetailOpenWhenNarrow] = useState(false)
    const [isCheckListExpanded, setIsCheckListExpanded] = useState(false)
    const { experiment } = useValues(experimentLogic)
    const { aggregationLabel } = useValues(groupsModel)
    const {
        reportHealthCheckExpanded,
        reportHealthCheckListToggled,
        reportHealthFindingOpened,
        reportHealthFindingOpenedByDefault,
        reportHealthSummaryOpened,
    } = useActions(experimentLogic)
    const listedChecks = listedHealthChecks(checks)
    const issues = healthIssues(findings)
    const notes = healthNotes(findings)
    const findingGroups = [
        { label: pluralize(issues.length, 'issue'), findings: issues },
        { label: pluralize(notes.length, 'note'), findings: notes },
    ].filter((group) => group.findings.length > 0)
    const selection = resolveHealthPanelSelection(pickedSelection, findings, listedChecks)
    const selectedIssueIndex =
        selection.kind === 'finding' ? issues.findIndex((issue) => healthFindingKey(issue) === selection.key) : -1
    const units = aggregationLabel(experiment.feature_flag?.filters?.aggregation_group_type_index, true).plural
    const checkOf = (key: HealthPanelCheck['key'] | null | undefined): HealthPanelCheck | null =>
        checks.find((check) => check.key === key) ?? null
    const isOutOfDate = (check: HealthPanelCheck | null): check is HealthPanelCheck =>
        check !== null && isHealthCheckOutOfDate(check, staleBefore)

    const detailRef = useRef<HTMLElement>(null)
    const isDetailOnScreen = (): boolean =>
        !!detailRef.current && getComputedStyle(detailRef.current).display !== 'none'

    // Without a pick, the panel opens the top issue by itself. That counts as opening it once per finding while the
    // panel stays mounted, and only where the detail is on screen: a narrow container shows the list instead.
    const reportedDefaultKeys = useRef(new Set<string>())
    const defaultFinding = pickedSelection === null && selection.kind === 'finding' ? selection.finding : null
    useEffect(() => {
        if (!defaultFinding || !detailRef.current || getComputedStyle(detailRef.current).display === 'none') {
            return
        }
        const key = healthFindingKey(defaultFinding)
        if (!reportedDefaultKeys.current.has(key)) {
            reportedDefaultKeys.current.add(key)
            reportHealthFindingOpenedByDefault(reportedFinding(defaultFinding))
        }
    }, [defaultFinding, reportHealthFindingOpenedByDefault])

    const showIssue = (index: number, openKind: 'next_issue' | 'previous_issue'): void => {
        const issue = issues[index]
        if (issue) {
            setPickedSelection({ kind: 'finding', key: healthFindingKey(issue) })
            reportHealthFindingOpened(reportedFinding(issue), openKind)
        }
    }

    // Returns whether the pick puts a detail on screen, which is what reports it as opened. The default selection
    // shows without a click, but only beside the list: a narrow container hides the detail behind the list, so there a
    // click opens even the item that is already picked. Only the container query knows the width, so ask the page.
    const select = (next: HealthPanelSelection, isSelected: boolean): boolean => {
        const opensDetail = !isSelected || !isDetailOnScreen()
        setPickedSelection(next)
        setIsDetailOpenWhenNarrow(true)
        return opensDetail
    }

    // A count on the overview opens the first item it stands for. The checks list starts collapsed, so a check count
    // expands it first, or the picked check would be missing from the list.
    const openFromOverview = (target: HealthPanelSelection): void => {
        if (target.kind === 'check') {
            setIsCheckListExpanded(true)
            const check = listedChecks.find(({ key }) => key === target.key)
            if (check) {
                reportHealthCheckExpanded(check, 'overview')
            }
        } else if (target.kind === 'finding') {
            const finding = findings.find((candidate) => healthFindingKey(candidate) === target.key)
            if (finding) {
                reportHealthFindingOpened(reportedFinding(finding), 'overview')
            }
        }
        select(target, false)
    }

    return (
        <div className="@container/health-checks w-full" data-attr="experiment-health-overview">
            <div className="flex flex-col @min-[48rem]/health-checks:flex-row">
                <nav
                    aria-label="Health checks"
                    className={cn(
                        'flex-col @min-[48rem]/health-checks:flex @min-[48rem]/health-checks:w-80 @min-[48rem]/health-checks:shrink-0 @min-[48rem]/health-checks:border-r',
                        isDetailOpenWhenNarrow ? 'hidden' : 'flex'
                    )}
                >
                    {/* An inner column, so the nav border keeps the panel height. Sticky offsets start inside the `p-4`
                        of `#main-content`, so the height leaves out that padding as well as the header. */}
                    <div className="flex flex-col @min-[48rem]/health-checks:sticky @min-[48rem]/health-checks:top-(--scene-layout-header-height) @min-[48rem]/health-checks:max-h-[calc(var(--scene-layout-rect-height,100dvh)_-_var(--scene-layout-header-height)_-_var(--spacing)*4)] @min-[48rem]/health-checks:overflow-y-auto">
                        <div className="flex flex-col gap-1 px-2 pt-2 pb-3.5">
                            <LemonButton
                                size="small"
                                fullWidth
                                active={selection.kind === 'overview'}
                                onClick={() => {
                                    if (select({ kind: 'overview' }, selection.kind === 'overview')) {
                                        reportHealthSummaryOpened('overview')
                                    }
                                }}
                                aria-current={selection.kind === 'overview' ? 'true' : undefined}
                                // pinned: `data-attr` value, so renaming it breaks autocapture insights
                                data-attr="experiment-health-summary-header"
                            >
                                <span className="flex items-center gap-2">
                                    <span className="text-sm font-semibold">Health checks</span>
                                    <LemonTag type="completion">Beta</LemonTag>
                                </span>
                            </LemonButton>
                            <div className="px-2">
                                <HealthChecksCoverageNote isDraft={isDraft} />
                            </div>
                        </div>
                        {findingGroups.length > 0 && (
                            // A note mounts, and so reports as shown, only when the reader opens the health tab. An issue
                            // reports once per load, from the header chip or from here, whichever shows it first.
                            <div className="flex flex-col gap-5 border-t px-4 py-3">
                                {findingGroups.map((group) => (
                                    <div key={group.label} className="flex flex-col gap-1.5">
                                        <HealthListCaption>{group.label}</HealthListCaption>
                                        <ul className="-mx-2 m-0 p-0 list-none flex flex-col gap-1">
                                            {group.findings.map((finding) => {
                                                const key = healthFindingKey(finding)
                                                const isSelected = selection.kind === 'finding' && selection.key === key
                                                const check = checkOf(finding.check)
                                                return (
                                                    <HealthFindingListItem
                                                        key={key}
                                                        finding={finding}
                                                        isSelected={isSelected}
                                                        outOfDateAsOf={
                                                            isOutOfDate(check) ? (check.as_of ?? null) : null
                                                        }
                                                        onSelect={() => select({ kind: 'finding', key }, isSelected)}
                                                    />
                                                )
                                            })}
                                        </ul>
                                    </div>
                                ))}
                            </div>
                        )}
                        <HealthCheckList
                            checks={listedChecks}
                            checksLoading={checksLoading}
                            exposureChecks={exposureChecks}
                            staleBefore={staleBefore}
                            selectedKey={selection.kind === 'check' ? selection.key : null}
                            isExpanded={isCheckListExpanded}
                            onToggle={() => {
                                setIsCheckListExpanded(!isCheckListExpanded)
                                reportHealthCheckListToggled(!isCheckListExpanded)
                            }}
                            onSelect={(check) => {
                                const isSelected = selection.kind === 'check' && selection.key === check.key
                                if (select({ kind: 'check', key: check.key }, isSelected)) {
                                    reportHealthCheckExpanded(check, 'list')
                                }
                            }}
                        />
                        <div className="border-t px-2 py-2">
                            <LemonButton
                                size="small"
                                fullWidth
                                active={selection.kind === 'setup'}
                                onClick={() => {
                                    if (select({ kind: 'setup' }, selection.kind === 'setup')) {
                                        reportHealthSummaryOpened('setup')
                                    }
                                }}
                                aria-current={selection.kind === 'setup' ? 'true' : undefined}
                                // pinned: `data-attr` value, so renaming it breaks autocapture insights
                                data-attr="experiment-health-setup"
                            >
                                <span className="font-normal">Setup and configuration</span>
                            </LemonButton>
                        </div>
                    </div>
                </nav>
                <section
                    ref={detailRef}
                    aria-label="Health check details"
                    className={cn(
                        'flex-1 min-w-0 flex-col gap-4 p-4 @min-[48rem]/health-checks:flex @min-[48rem]/health-checks:p-6 @min-[48rem]/health-checks:sticky @min-[48rem]/health-checks:top-(--scene-layout-header-height) @min-[48rem]/health-checks:self-start',
                        isDetailOpenWhenNarrow ? 'flex' : 'hidden'
                    )}
                >
                    <LemonButton
                        size="small"
                        icon={<IconChevronLeft />}
                        className="self-start @min-[48rem]/health-checks:hidden"
                        onClick={() => setIsDetailOpenWhenNarrow(false)}
                        data-attr="experiment-health-back-to-list"
                    >
                        All checks
                    </LemonButton>
                    {selection.kind === 'finding' ? (
                        <HealthFindingDetail
                            finding={selection.finding}
                            check={checkOf(selection.finding.check)}
                            splitCheck={checks.find(({ key }) => key === 'split_changed_mid_run')}
                            units={units}
                            exposures={exposures}
                            isOutOfDate={isOutOfDate(checkOf(selection.finding.check))}
                            pager={
                                selectedIssueIndex >= 0 && issues.length > 1 ? (
                                    <HealthIssuePager
                                        index={selectedIssueIndex}
                                        total={issues.length}
                                        onPrevious={() => showIssue(selectedIssueIndex - 1, 'previous_issue')}
                                        onNext={() => showIssue(selectedIssueIndex + 1, 'next_issue')}
                                    />
                                ) : undefined
                            }
                            onActedOn={onFindingActedOn}
                        />
                    ) : selection.kind === 'check' ? (
                        <HealthCheckDetail
                            check={selection.check}
                            units={units}
                            exposures={exposures}
                            isOutOfDate={isOutOfDate(selection.check)}
                        />
                    ) : selection.kind === 'overview' ? (
                        <HealthOverviewDetail
                            checks={listedChecks}
                            findings={findings}
                            checksLoading={checksLoading}
                            exposureChecks={exposureChecks}
                            onOpen={openFromOverview}
                        />
                    ) : (
                        <HealthSetupDetail setup={setup} exposures={exposures} />
                    )}
                </section>
            </div>
        </div>
    )
}
