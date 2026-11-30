import clsx from 'clsx'
import posthog from 'posthog-js'

import { IconInfo, IconWarning } from '@posthog/icons'

import { LemonButton } from 'lib/lemon-ui/LemonButton'
import { LemonDropdown } from 'lib/lemon-ui/LemonDropdown'
import { humanFriendlyNumber } from 'lib/utils/numbers'

import { QueryScanState } from '~/queries/nodes/DataNode/queryScan'
import { PredicateIndexUsage, PredicateIndexVerdict, PredicateQuickfix } from '~/queries/schema/schema-general'

import { QueryIndexUsageTable } from '../output-pane-tabs/QueryIndexUsageTable'
import { EditorQueryScanBanner } from './EditorQueryScanBanner'

function readsEveryRow(predicate: PredicateIndexUsage): boolean {
    return predicate.verdict !== PredicateIndexVerdict.Indexed
}

function summarize(predicates: PredicateIndexUsage[]): string {
    const total = predicates.length
    const scanning = predicates.filter(readsEveryRow).length

    // Says an index exists, not that the filter is cheap. Whether an index drops any data depends on
    // the table's sort order and the value being compared, which the report does not look at.
    if (scanning === 0) {
        return total === 1 ? '1 filter has an index' : `All ${total} filters have an index`
    }
    if (scanning === total) {
        return total === 1 ? '1 filter reads every row' : `${total} filters read every row`
    }
    return `${scanning} of ${total} filters read every row`
}

const SPEED_TIPS_OPENED_EVENT = 'sql-editor-speed-tips-opened'

function offersFix(predicate: PredicateIndexUsage): boolean {
    return !!(predicate.fix || predicate.fix_action || predicate.quickfix || predicate.ai_fix_prompt)
}

function tipCount(predicates: PredicateIndexUsage[], queryScan: QueryScanState | null): number {
    const fixableFindings = queryScan?.findings.filter((finding) => finding.actionable) ?? []
    return predicates.filter(offersFix).length + fixableFindings.length
}

function triggerLabel(
    tips: number,
    predicates: PredicateIndexUsage[],
    queryScan: QueryScanState | null
): string | null {
    if (tips > 0) {
        return tips === 1 ? '1 way to speed this up' : `${tips} ways to speed this up`
    }
    if (queryScan) {
        return `Scanned ${humanFriendlyNumber(queryScan.summary.rows_read)} rows`
    }
    return predicates.length > 0 ? summarize(predicates) : null
}

interface QuerySpeedTipsProps {
    predicates: PredicateIndexUsage[]
    queryScan: QueryScanState | null
    /** A refresh is in flight, so the report still describes the SQL the server last saw. */
    refreshing?: boolean
    /** The report does not describe the text the editor holds, so its offsets would land elsewhere. */
    stale?: boolean
    onApplyQuickfix?: (quickfix: PredicateQuickfix) => void
    onFixWithAI?: (prompt: string) => void
    fixWithAILoading?: boolean
}

export function QuerySpeedTips({
    predicates,
    queryScan,
    refreshing,
    stale,
    onApplyQuickfix,
    onFixWithAI,
    fixWithAILoading,
}: QuerySpeedTipsProps): JSX.Element | null {
    const tips = tipCount(predicates, queryScan)
    const label = triggerLabel(tips, predicates, queryScan)
    if (!label) {
        return null
    }

    return (
        <LemonDropdown
            closeOnClickInside={false}
            onVisibilityChange={(visible) => {
                if (visible) {
                    posthog.capture(SPEED_TIPS_OPENED_EVENT, {
                        tip_count: tips,
                        filter_count: predicates.length,
                        filters_reading_every_row: predicates.filter(readsEveryRow).length,
                        has_query_scan: !!queryScan,
                    })
                }
            }}
            placement="top-end"
            overlay={
                <div className="flex flex-col gap-2 max-w-160" data-attr="sql-editor-speed-tips">
                    {queryScan && <EditorQueryScanBanner />}
                    {predicates.length > 0 && (
                        <div className={clsx('flex flex-col gap-1 p-2', refreshing && 'opacity-60')}>
                            <span className="text-xs font-semibold">
                                {refreshing ? 'Checking filters' : summarize(predicates)}
                            </span>
                            <QueryIndexUsageTable
                                predicates={predicates}
                                stale={stale}
                                onApplyQuickfix={onApplyQuickfix}
                                onFixWithAI={onFixWithAI}
                                fixWithAILoading={fixWithAILoading}
                            />
                        </div>
                    )}
                </div>
            }
        >
            <LemonButton
                size="xsmall"
                type="tertiary"
                icon={
                    tips > 0 || predicates.some(readsEveryRow) ? <IconWarning className="text-warning" /> : <IconInfo />
                }
                data-attr="sql-editor-speed-tips-button"
            >
                {label}
            </LemonButton>
        </LemonDropdown>
    )
}
