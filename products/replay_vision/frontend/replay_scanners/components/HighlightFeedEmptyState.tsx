import { useActions, useValues } from 'kea'

import * as asleepPng from '@posthog/brand/hoggies/png/asleep'
import * as construction2Png from '@posthog/brand/hoggies/png/construction-2'
import * as errorPng from '@posthog/brand/hoggies/png/error'
import * as experimentPng from '@posthog/brand/hoggies/png/experiment'
import * as explorerPng from '@posthog/brand/hoggies/png/explorer'
import * as judgePng from '@posthog/brand/hoggies/png/judge'
import * as magnifyingPng from '@posthog/brand/hoggies/png/magnifying-glass'
import * as moneyPng from '@posthog/brand/hoggies/png/money'
import * as puzzlePng from '@posthog/brand/hoggies/png/puzzle'
import * as researchPng from '@posthog/brand/hoggies/png/research'
import * as robotPng from '@posthog/brand/hoggies/png/robot'
import * as trafficPng from '@posthog/brand/hoggies/png/traffic-controller'
import * as xRayPng from '@posthog/brand/hoggies/png/x-ray'

import { pngHoggie } from 'lib/brand/hoggies'
import { RestrictionScope, useRestrictedArea } from 'lib/components/RestrictedArea'
import { TeamMembershipLevel } from 'lib/constants'
import { type Dayjs, dayjs } from 'lib/dayjs'
import { LemonProgress } from 'lib/lemon-ui/LemonProgress/LemonProgress'
import { pluralize } from 'lib/utils/strings'
import { teamLogic } from 'scenes/teamLogic'
import { urls } from 'scenes/urls'

import { ProductKey } from '~/queries/schema/schema-general'
import { OnboardingStepKey } from '~/types'

import { formatCreditCount } from '../../utils/credits'
import { FEED_NOTE_MAX_ROWS, feedNoteRows } from '../feedNoteRows'
import type { HighlightFeedEmptyReason } from '../highlightFeedEmptyState'
import { feedWindowPhrase, highlightFeedLogic, longerFeedWindow } from '../highlightFeedLogic'
import { scannerStatus } from '../scannerStatus'
import { CreateScannerButton } from './CreateScannerButton'
import { type FeedEmptyNoteAction, type FeedEmptyNoteProps, FeedEmptyNote } from './FeedEmptyNote'
import { FeedNoteBox } from './FeedNoteBox'
import { FeedNoteFact } from './FeedNoteFact'
import { FeedNoteScannerRow } from './FeedNoteScannerRow'
import { HighlightFeedIntro } from './HighlightFeedIntro'

const ILLUSTRATION = {
    quiet: pngHoggie(magnifyingPng),
    off: pngHoggie(asleepPng),
    stuck: pngHoggie(judgePng),
    first: pngHoggie(researchPng),
    filter: pngHoggie(errorPng),
    noMatches: pngHoggie(puzzlePng),
    sampling: pngHoggie(construction2Png),
    experiment: pngHoggie(experimentPng),
    quota: pngHoggie(moneyPng),
    capped: pngHoggie(trafficPng),
    replay: pngHoggie(xRayPng),
    recordings: pngHoggie(explorerPng),
    failed: pngHoggie(robotPng),
}

const SEARCH: FeedEmptyNoteAction = {
    label: 'Search observations',
    to: urls.replayVisionSearch(),
    dataAttr: 'vision-feed-note-search',
}
// Pinned: data-attr values feed autocapture insights.
const SEE_USAGE: FeedEmptyNoteAction = {
    label: 'See usage',
    to: urls.replayVisionUsage(),
    dataAttr: 'vision-highlight-feed-see-usage',
}
const NEW_SCANNER = (
    <CreateScannerButton
        acceptedLabel="New scanner"
        dataAttr="vision-feed-note-new-scanner"
        type="secondary"
        size="medium"
    />
)

export type HighlightFeedNoteReason = HighlightFeedEmptyReason | 'feed-failed'

/**
 * The one screen the feed shows when it has no clips. Each reason names the cause and offers the fix:
 * one button when a single change clears it, or a row per scanner when each needs its own.
 */
export function HighlightFeedEmptyState({ reason }: { reason: HighlightFeedNoteReason }): JSX.Element {
    const { dateFrom, scanners, quota } = useValues(highlightFeedLogic)
    const { setDateFrom, loadFeed } = useActions(highlightFeedLogic)
    const { currentTeamLoading } = useValues(teamLogic)
    const { updateCurrentTeam } = useActions(teamLogic)
    // Same gate as the settings toggle that writes session_recording_opt_in.
    const replayRestricted = useRestrictedArea({
        scope: RestrictionScope.Project,
        minimumAccessLevel: TeamMembershipLevel.Admin,
    })

    if (reason === 'no-scanners') {
        return <HighlightFeedIntro />
    }

    const inWindow = feedWindowPhrase(dateFrom)
    const longerWindow = longerFeedWindow(dateFrom)
    const showLonger: FeedEmptyNoteAction | null = longerWindow
        ? {
              label: `Show ${longerWindow.label.toLowerCase()}`,
              onClick: () => setDateFrom(longerWindow.value),
              dataAttr: 'vision-highlight-feed-longer-window',
          }
        : null

    const rowsFor = (rowReason: HighlightFeedEmptyReason): React.ReactNode => {
        const rows = feedNoteRows(rowReason, scanners)
        const hidden = rows.length - FEED_NOTE_MAX_ROWS
        return (
            <>
                {rows.slice(0, FEED_NOTE_MAX_ROWS).map((row) => (
                    <FeedNoteScannerRow key={row.scanner.id} row={row} />
                ))}
                {hidden > 0 && (
                    <span className="text-xs text-secondary">
                        and {pluralize(hidden, 'more scanner', 'more scanners')}
                    </span>
                )}
            </>
        )
    }

    // Counted from the server status, so the note agrees with the rail's own labels.
    const checkTimes = scanners
        .map((scanner) => scannerStatus(scanner))
        .flatMap((status) => ('lastCheckedAt' in status ? [status.lastCheckedAt] : []))
    const lastChecked = checkTimes.reduce<Dayjs | null>(
        (latest, time) => (latest && latest.isAfter(time) ? latest : time),
        null
    )
    const resetsOn = quota?.period_end ? dayjs(quota.period_end).format('MMMM D') : null

    const notes: Record<Exclude<HighlightFeedNoteReason, 'no-scanners'>, FeedEmptyNoteProps> = {
        'quiet-window': {
            illustration: ILLUSTRATION.quiet,
            title: `Nothing stood out ${inWindow}`,
            body: 'Your scanners checked every new recording and none showed a failure, a struggle, or a payment problem worth flagging.',
            detail: (
                <FeedNoteFact tone="success">
                    {pluralize(checkTimes.length, 'scanner')} running
                    {lastChecked ? ` · last checked ${lastChecked.fromNow()}` : ''}
                </FeedNoteFact>
            ),
            primary: showLonger,
            secondary: SEARCH,
        },
        delayed: {
            illustration: ILLUSTRATION.quiet,
            title: `Nothing stood out ${inWindow}`,
            body: 'Your scanners are running, but checks are taking longer than usual, so the newest recordings may not be scanned yet.',
            detail: (
                <FeedNoteFact tone="warning">
                    {lastChecked ? `Last checked ${lastChecked.fromNow()}` : 'Checks are behind schedule'}
                </FeedNoteFact>
            ),
            primary: showLonger,
            secondary: SEARCH,
        },
        'first-scan': {
            illustration: ILLUSTRATION.first,
            title: 'Your scanners are doing their first scan',
            body: 'New scanners look over recent recordings first. Sessions that stand out show up here once that scan finishes.',
            detail: rowsFor('first-scan'),
            secondary: SEARCH,
        },
        'all-disabled': {
            illustration: ILLUSTRATION.off,
            title: 'All your scanners are turned off',
            body: "A scanner that's off doesn't look at new recordings, so nothing new reaches this feed.",
            detail: rowsFor('all-disabled'),
            secondary: NEW_SCANNER,
        },
        stuck: {
            illustration: ILLUSTRATION.stuck,
            title: 'None of your scanners can scan right now',
            body: 'Each one is stopped for a different reason. Fix any of them to start filling this feed again.',
            detail: rowsFor('stuck'),
            secondary: NEW_SCANNER,
        },
        'filter-error': {
            illustration: ILLUSTRATION.filter,
            title: "Your scanners' filters have errors",
            body: "A scanner can't pick recordings while its filters are broken, often because a property or cohort they use was renamed or deleted.",
            detail: rowsFor('filter-error'),
            secondary: NEW_SCANNER,
        },
        'no-matches': {
            illustration: ILLUSTRATION.noMatches,
            title: "Your filters didn't match any recent recordings",
            body: 'Your scanners are on, but no new recordings fit their filters, so there was nothing to scan.',
            detail: rowsFor('no-matches'),
            secondary: {
                label: 'Browse recordings',
                to: urls.replay(),
                dataAttr: 'vision-feed-note-browse-recordings',
            },
        },
        'no-sampling': {
            illustration: ILLUSTRATION.sampling,
            title: 'Sampling is set to 0%',
            body: "Your scanners are on, but they're set to scan none of the recordings that match. Raise the sampling rate to start scanning.",
            detail: rowsFor('no-sampling'),
            secondary: NEW_SCANNER,
        },
        'experiment-paused': {
            illustration: ILLUSTRATION.experiment,
            title: 'Waiting for your experiment to run',
            body: "These scanners only watch sessions in an experiment. They're paused while it isn't running and start again on their own once it does.",
            detail: rowsFor('experiment-paused'),
            secondary: NEW_SCANNER,
        },
        'all-capped': {
            illustration: ILLUSTRATION.capped,
            title: 'Every running scanner hit its own limit',
            body: 'Each scanner stops at the monthly credit limit set for it. They start again when credits reset, or as soon as you raise a limit.',
            detail: rowsFor('all-capped'),
            secondary: SEE_USAGE,
        },
        'quota-exhausted': {
            illustration: ILLUSTRATION.quota,
            title: "You've used this period's Replay Vision credits",
            body: resetsOn
                ? `Scanning is paused for every scanner until credits reset on ${resetsOn}. Raise the limit to keep scanning now.`
                : 'Scanning is paused for every scanner until credits reset. Raise the limit to keep scanning now.',
            detail: quota?.credit_limit ? (
                <FeedNoteBox>
                    <div className="flex w-full flex-col gap-1.5">
                        <div className="flex justify-between text-sm">
                            <span className="font-semibold">
                                {quota.credits_used.toLocaleString('en-US')} of {formatCreditCount(quota.credit_limit)}
                            </span>
                            {resetsOn && <span className="text-secondary">resets {resetsOn}</span>}
                        </div>
                        <LemonProgress
                            percent={(quota.credits_used / quota.credit_limit) * 100}
                            strokeColor="var(--danger)"
                        />
                    </div>
                </FeedNoteBox>
            ) : null,
            primary: {
                label: 'Raise the limit',
                to: urls.organizationBilling([ProductKey.REPLAY_VISION]),
                dataAttr: 'vision-feed-note-raise-org-limit',
            },
            secondary: SEE_USAGE,
        },
        'replay-off': {
            illustration: ILLUSTRATION.replay,
            title: 'Session replay is off for this project',
            body: 'Scanners watch session recordings, so they have nothing to scan until recording is on. They start again as soon as new sessions are recorded.',
            detail: <FeedNoteFact tone="danger">Recording is off for this project</FeedNoteFact>,
            primary: {
                label: 'Turn on session replay',
                onClick: () => updateCurrentTeam({ session_recording_opt_in: true }),
                loading: currentTeamLoading,
                disabledReason: replayRestricted ? 'Ask a project admin to turn on session replay' : null,
                dataAttr: 'vision-feed-note-enable-replay',
            },
            secondary: {
                label: 'Recording settings',
                to: urls.settings('environment-replay'),
                dataAttr: 'vision-feed-note-replay-settings',
            },
        },
        'no-recordings': {
            illustration: ILLUSTRATION.recordings,
            title: 'No recordings have come in yet',
            body: "Session replay is on, but this project hasn't recorded a session recently. Check that the PostHog snippet runs on your site, then load a page.",
            detail: <FeedNoteFact tone="warning">No recordings in the last 30 days</FeedNoteFact>,
            primary: {
                label: 'Set up session replay',
                to: urls.onboarding({ productKey: ProductKey.SESSION_REPLAY, stepKey: OnboardingStepKey.INSTALL }),
                dataAttr: 'vision-feed-note-set-up-replay',
            },
            secondary: {
                label: 'Troubleshooting docs',
                to: 'https://posthog.com/docs/session-replay/troubleshooting',
                targetBlank: true,
                dataAttr: 'vision-feed-note-replay-docs',
            },
        },
        'feed-failed': {
            illustration: ILLUSTRATION.failed,
            title: "Couldn't load your highlights",
            body: 'Something went wrong while loading the feed. Your scanners keep running, so nothing is lost. Try again, and if it keeps happening, contact support.',
            primary: { label: 'Try again', onClick: () => loadFeed(), dataAttr: 'vision-feed-note-retry' },
            secondary: SEARCH,
        },
    }

    return <FeedEmptyNote {...notes[reason]} data-attr={`vision-feed-note-${reason}`} />
}
