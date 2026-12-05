import { useActions, useValues } from 'kea'
import { useEffect, useRef } from 'react'

import { LemonButton, Link } from '@posthog/lemon-ui'

import { FlaggedFeature } from 'lib/components/FlaggedFeature'
import { FEATURE_FLAGS } from 'lib/constants'
import { urls } from 'scenes/urls'

import { captureScoutFleetViewed, captureScratchpadLinkClicked } from '../../../inboxAnalytics'
import { scoutFleetLogic } from '../../../logics/scoutFleetLogic'
import { SCOUT_ROSTER_WINDOW_LABEL, SCOUT_RUNS_PER_SCOUT_LABEL } from '../../../utils/scoutRunsWindow'
import { CardSkeleton } from '../../cards/CardSkeleton'
import { ScoutAlphaBanner } from './ScoutAlphaBanner'
import { ScoutHelperSkillLinks } from './ScoutHelperSkillLinks'
import { ScoutsEmptyState } from './ScoutsEmptyState'
import { ScoutsRosterFilters } from './ScoutsRosterFilters'
import { ScoutsRosterList } from './ScoutsRosterList'
import { ScoutsRosterStats } from './ScoutsRosterStats'
import { ScoutSuggestionsStrip } from './ScoutSuggestionsStrip'

// The same centered column as the Reports tab, so the two tabs line up when switching between them.
const ROSTER_COLUMN_CLASS = '@container mx-auto flex w-full max-w-4xl flex-col gap-4 px-6 py-3'

/**
 * The scout roster: a toolbar (search, filters, sort on the left; the troop's headline numbers on
 * the right) over one column of scout cards, in the same layout as the report list. Creating a scout
 * stays in the scene header, so it is reachable even when the filters narrow the roster to nothing.
 */
export function ScoutsRoster(): JSX.Element {
    const {
        scoutConfigs,
        scoutConfigsLoading,
        scoutFleetSynced,
        scoutFleetSyncOutcome,
        enabledCount,
        customScoutCount,
    } = useValues(scoutFleetLogic)
    const { loadScoutConfigs, materializeScoutFleet, startRunsPolling, stopRunsPolling } = useActions(scoutFleetLogic)

    useEffect(() => {
        startRunsPolling()
        return () => stopRunsPolling()
    }, [startRunsPolling, stopRunsPolling])

    // Opening the roster is what materializes the fleet, so a project the coordinator never reached
    // still gets its scouts. The logic decides whether a sync is actually owed.
    useEffect(() => {
        materializeScoutFleet()
    }, [materializeScoutFleet])

    // Roster shape once per opening, the first time the fleet resolves. A failed load stays `null`
    // and reports nothing — an unreachable scout API isn't an empty troop. The report waits for the
    // materialization either way: an empty troop that is about to arrive is never counted as no
    // troop, and `sync_outcome` only means something once the sync has settled.
    const fleetViewedFiredRef = useRef(false)
    useEffect(() => {
        if (scoutConfigs === null || !scoutFleetSynced || fleetViewedFiredRef.current) {
            return
        }
        fleetViewedFiredRef.current = true
        captureScoutFleetViewed({
            scoutCount: scoutConfigs.length,
            enabledCount,
            customCount: customScoutCount,
            dryRunCount: scoutConfigs.filter((config) => !config.emit).length,
            syncOutcome: scoutFleetSyncOutcome,
        })
    }, [scoutConfigs, scoutFleetSynced, scoutFleetSyncOutcome, enabledCount, customScoutCount])

    if (scoutConfigsLoading && scoutConfigs === null) {
        return (
            <div className={ROSTER_COLUMN_CLASS}>
                <CardSkeleton count={3} variant="cards" dashed={false} />
            </div>
        )
    }

    // A failed request must not masquerade as an empty troop – a missing scope or
    // regional rollout gap would otherwise be indistinguishable from "no scouts yet".
    if (scoutConfigs === null) {
        return (
            <div className={ROSTER_COLUMN_CLASS}>
                <div className="flex items-center gap-3 rounded border border-danger bg-danger-highlight px-4 py-3.5">
                    <span className="flex-1 text-xs text-danger">
                        Couldn't load the scout roster. The scout API may be unavailable or this project may not be
                        enrolled yet.
                    </span>
                    <LemonButton type="secondary" size="small" status="danger" onClick={() => loadScoutConfigs()}>
                        Retry
                    </LemonButton>
                </div>
            </div>
        )
    }

    // An empty fleet before the first sync settles is a troop still being assembled, not an empty
    // one — showing the empty state here would tell people to create a scout moments before their
    // canonical fleet lands.
    if (scoutConfigs.length === 0) {
        return (
            <div className={ROSTER_COLUMN_CLASS}>
                {scoutFleetSynced ? <ScoutsEmptyState /> : <CardSkeleton count={3} variant="cards" dashed={false} />}
            </div>
        )
    }

    return (
        <div className={ROSTER_COLUMN_CLASS}>
            <ScoutAlphaBanner />
            <ScoutSuggestionsStrip />
            <div className="flex flex-wrap items-center gap-x-4 gap-y-2">
                <ScoutsRosterFilters />
                <ScoutsRosterStats />
            </div>
            <ScoutsRosterList />
            <div className="flex flex-col gap-1 pt-1">
                <span className="text-xs text-muted">
                    <FlaggedFeature
                        flag={FEATURE_FLAGS.SELF_DRIVING_USAGE_DISPLAY}
                        fallback={<span>The totals above cover the {SCOUT_ROSTER_WINDOW_LABEL}. </span>}
                    >
                        <span>
                            Run and report totals cover the {SCOUT_ROSTER_WINDOW_LABEL}. Usage covers the last 30 days,
                            with a{' '}
                            <Link
                                to={urls.settings('environment-self-driving', 'self-driving-usage')}
                                data-attr="inbox-scouts-open-usage-breakdown"
                            >
                                breakdown by source
                            </Link>{' '}
                            in settings.{' '}
                        </span>
                    </FlaggedFeature>
                    Each scout's run strip shows its {SCOUT_RUNS_PER_SCOUT_LABEL}, so scouts on different schedules stay
                    comparable. New scouts are created as skills in your PostHog project, under the name you give them.{' '}
                    <Link to={urls.inboxRuns()} data-attr="inbox-open-runs">
                        See every recent run
                    </Link>{' '}
                    or{' '}
                    <Link
                        to={urls.inboxScratchpad()}
                        onClick={() =>
                            captureScratchpadLinkClicked({ entryPoint: 'roster_footer', surface: 'fleet_list' })
                        }
                        data-attr="inbox-open-scratchpad"
                    >
                        see what your scouts have learned
                    </Link>
                    .
                </span>
                <ScoutHelperSkillLinks />
            </div>
        </div>
    )
}
