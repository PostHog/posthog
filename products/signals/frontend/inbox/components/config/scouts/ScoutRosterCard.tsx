import { useActions, useValues } from 'kea'
import { memo } from 'react'

import { Link } from '@posthog/lemon-ui'

import { FlaggedFeature } from 'lib/components/FlaggedFeature'
import { FEATURE_FLAGS } from 'lib/constants'
import { useFeatureFlag } from 'lib/hooks/useFeatureFlag'
import { cn } from 'lib/utils/css-classes'
import { pluralize } from 'lib/utils/strings'
import { teamLogic } from 'scenes/teamLogic'
import { urls } from 'scenes/urls'

import { ScoutRosterSpaceNote } from '../../../../spaces/scouts/ScoutRosterSpaceNote'
import { scoutFleetLogic } from '../../../logics/scoutFleetLogic'
import { nextRunAt, SCOUT_GROUP_LABEL, ScoutRosterRow, scoutSubtitle } from '../../../utils/scoutGroups'
import { runStripEmptyLabel, scoutDisplayName } from '../../../utils/scoutRunsWindow'
import { scoutSpendLimit, scoutSpendLimitRateText } from '../../../utils/scoutSpendLimit'
import { inboxCardRowClassName } from '../../cards/inboxCardRowClassName'
import { ScoutSpendLabel } from '../../spend/ScoutSpendLabel'
import { ScoutDeprecationBadge, ScoutExemptionBadge, ScoutLifecycleBadge, ScoutSpendLimitBadge } from './ScoutBadges'
import { ScoutCadenceLabel } from './ScoutCadenceLabel'
import { ScoutEnabledSwitch } from './ScoutConfigControls'
import { ScoutNextRunLabel } from './ScoutNextRunLabel'
import { ScoutReportActionsTag } from './ScoutReportActionsTag'
import { ScoutRosterRunBoxes } from './ScoutRosterRunBoxes'
import { ScoutRunBillingBadge } from './ScoutRunBillingBadge'
import { ScoutSpendLimitUsage } from './ScoutSpendLimitUsage'
import { ScoutStatusDot } from './ScoutStatusDot'
import { ScoutToolsTag } from './ScoutToolsTag'
import { ScoutWriteAccessTag } from './ScoutWriteAccessTag'

const SUBTITLE_TONE_CLASS = {
    danger: 'text-danger',
    warning: 'text-warning',
    muted: 'text-secondary',
} as const

function MetaSeparator(): JSX.Element {
    return <span aria-hidden>·</span>
}

/**
 * One scout in the roster, in the same row shape as the report cards: status dot, name, what it
 * last checked, and its cadence on the left; the recent-run strip and the on/off switch on the
 * right. The body links to the scout page. The run boxes and the switch sit outside that link, so
 * a run box opens its task and the switch flips the scout without opening it.
 *
 * Memoized: a roster row keeps its identity while the search box narrows the list, so typing
 * re-renders only the cards that entered or left it.
 */
export const ScoutRosterCard = memo(function ScoutRosterCard({ row }: { row: ScoutRosterRow }): JSX.Element {
    const { config, group } = row
    const { rollups, updatingScoutIds, scoutRunsLoadedOnce, scoutRunsCoverFleet } = useValues(scoutFleetLogic)
    const { updateScoutConfig } = useActions(scoutFleetLogic)
    const { currentTeam } = useValues(teamLogic)
    const now = new Date()
    const rollup = rollups.get(config.skill_name)
    const runs = rollup?.runs ?? []
    // Over the same recent runs as the strip, so the count and the boxes describe one window.
    const sentMessageCount = rollup?.sentMessageCount ?? 0
    const subtitle = scoutSubtitle(config, rollup, now)
    // Only enabled scouts have a next run; a paused one would otherwise carry an empty dash.
    const hasNextRun = nextRunAt(config, currentTeam?.timezone ?? 'UTC', now) !== null
    const spendLimitEnabled = useFeatureFlag('SCOUTS_SPEND_LIMIT')
    const spendLimit = scoutSpendLimit(config)

    return (
        <div className={cn(inboxCardRowClassName(false), !config.enabled && 'opacity-65')}>
            <Link
                to={urls.inboxScout(config.skill_name)}
                className="flex min-w-0 flex-1 items-start gap-3 text-left text-inherit no-underline"
                data-attr="inbox-scout-card"
            >
                <span className="flex h-5 shrink-0 items-center">
                    <ScoutStatusDot group={group} />
                </span>
                <div className="flex min-w-0 flex-1 flex-col gap-1">
                    <div className="flex min-w-0 flex-wrap items-center gap-2">
                        <span className="min-w-0 truncate text-sm font-semibold leading-snug">
                            {scoutDisplayName(config)}
                        </span>
                        <ScoutWriteAccessTag writeScopes={config.write_scopes} emit={config.emit} />
                        <ScoutReportActionsTag reportActions={config.report_actions} emit={config.emit} />
                        <ScoutToolsTag allowedTools={config.allowed_mcp_tools} />
                        <ScoutExemptionBadge config={config} group={group} />
                        <ScoutRunBillingBadge config={config} />
                        <ScoutLifecycleBadge config={config} />
                        <ScoutDeprecationBadge config={config} />
                    </div>
                    {subtitle && (
                        <p className={cn('m-0 line-clamp-1 text-xs leading-snug', SUBTITLE_TONE_CLASS[subtitle.tone])}>
                            {subtitle.text}
                        </p>
                    )}
                    <div className="mt-1 flex flex-wrap items-center gap-x-1.5 gap-y-1 text-xs leading-none text-tertiary select-none">
                        {spendLimitEnabled && config.spend_limit_reached ? (
                            <ScoutSpendLimitBadge config={config} />
                        ) : (
                            <span>{SCOUT_GROUP_LABEL[group]}</span>
                        )}
                        <MetaSeparator />
                        <span>
                            <ScoutCadenceLabel config={config} />
                        </span>
                        <ScoutRosterSpaceNote spaceId={config.space_id} />
                        {hasNextRun && (
                            <>
                                <MetaSeparator />
                                <span className="tabular-nums">
                                    Next run <ScoutNextRunLabel config={config} />
                                </span>
                            </>
                        )}
                        {sentMessageCount > 0 && (
                            <>
                                <MetaSeparator />
                                <span className="tabular-nums">{pluralize(sentMessageCount, 'message')} sent</span>
                            </>
                        )}
                        {spendLimitEnabled && (
                            <>
                                <MetaSeparator />
                                {spendLimit ? (
                                    <ScoutSpendLimitUsage
                                        limit={spendLimit}
                                        text={scoutSpendLimitRateText(spendLimit)}
                                    />
                                ) : (
                                    <span className="text-muted">No limit</span>
                                )}
                            </>
                        )}
                    </div>
                    <FlaggedFeature flag={FEATURE_FLAGS.SELF_DRIVING_USAGE_DISPLAY}>
                        <ScoutSpendLabel skillName={config.skill_name} average />
                    </FlaggedFeature>
                </div>
            </Link>
            <div className="flex shrink-0 items-center justify-between gap-4 @lg:justify-end @lg:self-stretch @lg:border-l @lg:border-primary @lg:pl-3">
                {/* A fixed strip width on wide rows keeps every row's newest run on one vertical line. */}
                <div className="flex min-w-0 justify-end @lg:w-52">
                    {runs.length > 0 ? (
                        <ScoutRosterRunBoxes runs={runs} />
                    ) : (
                        // Until the runs request has landed once, an empty rollup means "not
                        // loaded", not "never ran"; the poll retries a failed load on its own. Past
                        // the fleet the response covers it means neither, so the card says so.
                        <span className="text-xs text-muted">
                            {runStripEmptyLabel({
                                loadedOnce: scoutRunsLoadedOnce,
                                coversFleet: scoutRunsCoverFleet,
                            })}
                        </span>
                    )}
                </div>
                <ScoutEnabledSwitch
                    config={config}
                    onUpdate={updateScoutConfig}
                    updating={updatingScoutIds.includes(config.id)}
                />
            </div>
        </div>
    )
})
