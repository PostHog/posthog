import '../detail/QuillReportDetail.scss'
import '../tabs/QuillInboxList.scss'

import { useActions, useValues } from 'kea'
import { memo } from 'react'

import { canResolveReport } from '@posthog/agent-contracts/signal-report-state'
import { IconArrowRight, IconEllipsis } from '@posthog/icons'
import { LemonTag, ProfilePicture, Tooltip } from '@posthog/lemon-ui'
import { Button, DropdownMenu, DropdownMenuContent, DropdownMenuItem, DropdownMenuTrigger } from '@posthog/quill'

import { LinkPrimitive } from 'lib/lemon-ui/Link'
import { sourceIcon } from 'scenes/project-homepage/today/todayRowIcons'
import { reportSourceLine, reportTitle } from 'scenes/project-homepage/today/todaySignalReports'
import { urls } from 'scenes/urls'
import { userLogic } from 'scenes/userLogic'

import { todayShellLogic } from '~/layout/today/todayShellLogic'

import { spaceReportsListLogicProps } from '../../../spaces/reports/reportSpaceIds'
import { ReportSpaceRowActions } from '../../../spaces/reports/ReportSpaceRowActions'
import { useSelfDrivingSpacesEnabled } from '../../../spaces/selfDrivingSpaces'
import type { SpaceId } from '../../../spaces/spaceTypes'
import { inboxBulkActionsLogic } from '../../logics/inboxBulkActionsLogic'
import type { InboxRankingSortField } from '../../logics/inboxFiltersLogic'
import {
    type ReportListLogicProps,
    type ReportListSectionKey,
    reportListLogic,
    sectionListLogicProps,
} from '../../logics/reportListLogic'
import { InboxReportSectionKey, SignalReport, SignalReportStatus } from '../../types'
import { reportOutcomeLabel, reportOutcomeNote } from '../../utils/dismissalReasons'
import { inboxReportDetailUrl } from '../../utils/inboxReportUrls'
import { isReportClaimable, reportClaimant } from '../../utils/reportClaim'
import { reportOwnerKind } from '../../utils/reportFacts'
import { QuillReportFacts } from '../detail/QuillReportFacts'
import { useReportResolve } from '../detail/useReportResolve'
import { ReportCardLinkStrip } from './ReportCardLinkStrip'
import { ReportCardPersonalReason } from './ReportCardPersonalReason'
import { ReportCardRankingPill } from './ReportCardRankingPill'
import { ReportCardRankingTag } from './ReportCardRankingTag'
import { ReportCardTagChips } from './ReportCardTagChips'
import { useReportCardSelection } from './useReportCardSelection'
import { useReportDismiss } from './useReportDismiss'

// A row stacks its icons in a column, so more than 2 would make the row taller than its text.
const MAX_ICONS = 2

export interface QuillReportRowDisplay {
    timestampField: 'created_at' | 'updated_at'
    /** The active model sort, if any. The row then shows the report's score for that model. */
    rankingSortField: InboxRankingSortField | null
    /** The Recommended list asked for score pills. A model sort shows its own tag instead. */
    rankingPill: boolean
    /** The list is in the user's personal order. The row then shows the reason for the report's place. */
    personalSort: boolean
    hideOwnClaim: boolean
    showTags: boolean
    linkStrips: boolean
}

export interface QuillReportRowSpaceContext {
    spaceId: SpaceId
    backUrl?: string
    onRemove: () => void
}

function resolveReportRowListProps(
    sectionKey: ReportListSectionKey,
    spaceContext: QuillReportRowSpaceContext | undefined
): ReportListLogicProps {
    return spaceContext
        ? spaceReportsListLogicProps(spaceContext.spaceId)
        : sectionListLogicProps(sectionKey as InboxReportSectionKey)
}

function resolveReportRowUrl(reportId: string, spaceContext: QuillReportRowSpaceContext | undefined): string {
    return spaceContext?.backUrl
        ? inboxReportDetailUrl(reportId, spaceContext.backUrl)
        : urls.inboxReport('reports', reportId)
}

function isReportRowSelectable(isResolved: boolean, spaceContext: QuillReportRowSpaceContext | undefined): boolean {
    return !isResolved && !spaceContext
}

function hasPhoneReportRowActions(actionsCount: number, spacesEnabled: boolean): boolean {
    return actionsCount > 0 || spacesEnabled
}

interface RowAction {
    key: string
    label: string
    loading?: boolean
    onClick: (event: React.MouseEvent) => void
}

export const QuillReportRow = memo(function QuillReportRow({
    report,
    sectionKey,
    spaceContext,
    timestampField,
    rankingSortField,
    rankingPill,
    personalSort,
    hideOwnClaim,
    showTags,
    linkStrips,
}: {
    report: SignalReport
    sectionKey: ReportListSectionKey
    spaceContext?: QuillReportRowSpaceContext
} & QuillReportRowDisplay): JSX.Element {
    const { user } = useValues(userLogic)
    const { phoneLayout } = useValues(todayShellLogic)
    const spacesEnabled = useSelfDrivingSpacesEnabled()
    const listLogic = reportListLogic(resolveReportRowListProps(sectionKey, spaceContext))
    const { claimSavingReportIds } = useValues(listLogic)
    const { dismissReport, removeReport, restoreReport, setReportClaimed } = useActions(listLogic)
    const title = reportTitle(report)
    const myUuid = user?.uuid ?? null
    const holder = reportClaimant(report)
    const claimant = hideOwnClaim && !!myUuid && holder?.uuid === myUuid ? null : holder
    const ownerKind = reportOwnerKind(report, myUuid)
    const isResolved = report.status === SignalReportStatus.RESOLVED
    const isDismissed = report.status === SignalReportStatus.SUPPRESSED
    const outcomeLabel = reportOutcomeLabel(report)
    const showsTags = showTags && (report.tags?.length ?? 0) > 0
    const ranking = rankingSortField ? (
        <ReportCardRankingTag report={report} sortField={rankingSortField} />
    ) : rankingPill ? (
        <ReportCardRankingPill report={report} personalSort={personalSort} />
    ) : null
    const personalReason = personalSort ? report.personal_reason : null
    const linkSummary = linkStrips ? (report.link_summary ?? null) : null
    const sources = reportSourceLine(report)
    const icons = [...new Set(report.source_products?.length ? report.source_products : [undefined])]
        .slice(0, MAX_ICONS)
        .map(sourceIcon)

    // Hold a row, or Shift-click it, to select it. A click on a row action is not a selection gesture. Every row but a
    // resolved one is selectable, as in the control list.
    const { isSelected, cardHandlers } = useReportCardSelection(
        report.id,
        isReportRowSelectable(isResolved, spaceContext)
    )

    const { isDismissing, onDismissClick } = useReportDismiss({
        reportId: report.id,
        cardTitle: title,
        report,
        surface: 'list_row',
        onDismiss: (dismissal) => dismissReport(report.id, dismissal),
    })
    const { isResolving, onResolveClick } = useReportResolve({
        report,
        surface: 'list_row',
        onResolved: () => {
            removeReport(report.id)
            inboxBulkActionsLogic.actions.reportStateChanged()
        },
    })

    // The same actions per state as the control card and its context menu: a resolved report is terminal, and a
    // refunded dismissed report cannot be restored.
    const actions: RowAction[] = isResolved
        ? []
        : isDismissed
          ? report.refund
              ? []
              : [
                    {
                        key: 'restore',
                        label: 'Restore',
                        onClick: () => restoreReport(report.id, 'list_row'),
                    },
                ]
          : [
                ...(isReportClaimable(report, myUuid)
                    ? [
                          {
                              key: 'claim',
                              label: 'Claim',
                              loading: claimSavingReportIds.includes(report.id),
                              onClick: () => setReportClaimed(report, true, 'list_row'),
                          },
                      ]
                    : canResolveReport(report)
                      ? [{ key: 'resolve', label: 'Resolve', loading: isResolving, onClick: onResolveClick }]
                      : []),
                { key: 'dismiss', label: 'Dismiss', loading: isDismissing, onClick: onDismissClick },
            ]

    return (
        <li className="QuillReportRow group/report" data-selected={isSelected} data-attr="inbox-report-row">
            <span className="QuillReportRow__icons" title={sources.title || sources.line}>
                {icons.map((icon, index) => (
                    // eslint-disable-next-line react/forbid-dom-props
                    <span key={index} className="QuillReportRow__icon" style={{ color: icon.color }}>
                        {icon.glyph}
                    </span>
                ))}
            </span>
            <div className="min-w-0">
                {/* The related-report strip sits outside the selection gestures, so its links take their own clicks. */}
                <div {...cardHandlers}>
                    <LinkPrimitive
                        to={resolveReportRowUrl(report.id, spaceContext)}
                        className="QuillReportRow__link"
                        data-attr="inbox-report-row-link"
                    >
                        <span className="QuillReportRow__title">{title}</span>
                        <QuillReportFacts
                            report={report}
                            timestampField={timestampField}
                            className="mt-0.5 flex flex-wrap items-center gap-x-1.5"
                        />
                        {personalReason && (
                            <div className="QuillReportRow__reason">
                                <ReportCardPersonalReason reason={personalReason} />
                            </div>
                        )}
                    </LinkPrimitive>
                    {(outcomeLabel || ranking || showsTags) && (
                        <div className="QuillReportRow__extras mt-1.5 flex min-w-0 flex-wrap items-center gap-2 text-xs text-tertiary">
                            {outcomeLabel && (
                                <Tooltip title={reportOutcomeNote(report)}>
                                    <LemonTag
                                        size="small"
                                        icon={
                                            <span
                                                className={
                                                    report.status === SignalReportStatus.RESOLVED
                                                        ? 'size-1.5 shrink-0 rounded-full bg-success'
                                                        : 'size-1.5 shrink-0 rounded-full bg-danger'
                                                }
                                            />
                                        }
                                        data-attr="inbox-report-row-outcome"
                                    >
                                        {outcomeLabel}
                                    </LemonTag>
                                </Tooltip>
                            )}
                            {ranking}
                            {showsTags && (
                                <span className="flex min-w-0 flex-1 items-center">
                                    <ReportCardTagChips report={report} />
                                </span>
                            )}
                        </div>
                    )}
                </div>
                {linkSummary && (
                    <div className="QuillReportRow__extras @container mt-2 overflow-hidden rounded-md border border-primary [&>*]:border-t-0">
                        <ReportCardLinkStrip report={report} summary={linkSummary} />
                    </div>
                )}
            </div>
            <div className="QuillReportRow__end">
                {!phoneLayout && (
                    <span className="QuillReportRow__actions">
                        {actions.map((action) => (
                            <Button
                                key={action.key}
                                size="sm"
                                variant="link-muted"
                                loading={action.loading}
                                onClick={action.onClick}
                                data-attr={`inbox-report-row-${action.key}`}
                            >
                                {action.label}
                            </Button>
                        ))}
                        {spacesEnabled && (
                            <ReportSpaceRowActions
                                report={report}
                                layout="inline"
                                onRemoveFromSpace={spaceContext?.onRemove}
                            />
                        )}
                    </span>
                )}
                {claimant && (
                    <span className={ownerKind.endsWith('agent') ? 'QuillReportOwner__agent' : undefined}>
                        <ProfilePicture user={claimant} size="sm" />
                    </span>
                )}
                {phoneLayout && hasPhoneReportRowActions(actions.length, spacesEnabled) ? (
                    // A phone has no hover, so the same actions sit behind a menu that is always there.
                    <DropdownMenu>
                        <DropdownMenuTrigger
                            render={
                                <Button
                                    size="icon-sm"
                                    variant="link-muted"
                                    aria-label="More actions"
                                    data-attr="inbox-report-row-more"
                                />
                            }
                        >
                            <IconEllipsis />
                        </DropdownMenuTrigger>
                        <DropdownMenuContent align="end">
                            {actions.map((action) => (
                                <DropdownMenuItem
                                    key={action.key}
                                    disabledReason={action.loading ? 'Working…' : undefined}
                                    onClick={action.onClick}
                                    data-attr={`inbox-report-row-${action.key}`}
                                >
                                    {action.label}
                                </DropdownMenuItem>
                            ))}
                            {spacesEnabled && (
                                <ReportSpaceRowActions
                                    report={report}
                                    layout="menu"
                                    onRemoveFromSpace={spaceContext?.onRemove}
                                />
                            )}
                        </DropdownMenuContent>
                    </DropdownMenu>
                ) : (
                    <IconArrowRight className="QuillReportRow__arrow" aria-hidden />
                )}
            </div>
        </li>
    )
})
