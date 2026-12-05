import { useValues } from 'kea'
import { router } from 'kea-router'

import { IconArrowUpRight, IconEllipsis, IconX } from '@posthog/icons'
import {
    Badge,
    Button,
    Card,
    DropdownMenu,
    DropdownMenuContent,
    DropdownMenuItem,
    DropdownMenuSeparator,
    DropdownMenuTrigger,
    Text,
    cn,
} from '@posthog/quill'

import { TZLabel } from 'lib/components/TZLabel'
import { LinkPrimitive } from 'lib/lemon-ui/Link'
import { shortTimeZone } from 'lib/utils/timezones'
import { teamLogic } from 'scenes/teamLogic'
import { urls } from 'scenes/urls'

import type { SignalScoutConfigApi } from 'products/signals/frontend/generated/api.schemas'

import { scoutCadenceLabel, scoutCadenceNamesClockTime } from '../../inbox/utils/scoutGroups'
import {
    deriveRunOutcome,
    scoutDisplayName,
    type ScoutRollup,
    scoutRunOutcomeLabel,
} from '../../inbox/utils/scoutRunsWindow'
import {
    scoutEmptyRunHistoryLabel,
    scoutRowStatus,
    type ScoutRunHistoryState,
    scoutRunOutcomeToneClass,
} from './spaceScoutsUtils'

export interface SpaceScoutRowProps {
    scout: SignalScoutConfigApi
    rollup: ScoutRollup | undefined
    runHistoryState?: ScoutRunHistoryState
    runHistoryFailed?: boolean
    onRequestDetach: (scout: SignalScoutConfigApi) => void
}

export function SpaceScoutRow({
    scout,
    rollup,
    runHistoryState = 'loaded',
    runHistoryFailed = false,
    onRequestDetach,
}: SpaceScoutRowProps): JSX.Element {
    const { currentTeam } = useValues(teamLogic)
    const now = new Date()
    const name = scoutDisplayName(scout)
    const status = scoutRowStatus(scout, rollup, now)
    const cadence = scoutCadenceLabel(scout)
    const timezone = currentTeam?.timezone
    const timezoneLabel = scoutCadenceNamesClockTime(scout) && timezone ? (shortTimeZone(timezone) ?? timezone) : null
    const latestRun = rollup?.latestRun ?? null
    const lastRunAt = latestRun ? (latestRun.started_at ?? latestRun.completed_at ?? latestRun.created_at) : null
    const lastRunOutcome = latestRun ? deriveRunOutcome(latestRun, now) : null
    const lastRunOutcomeText = latestRun ? scoutRunOutcomeLabel(latestRun, now) : null
    const emptyRunHistoryLabel = latestRun ? null : scoutEmptyRunHistoryLabel(runHistoryState)
    const scoutUrl = urls.inboxScout(scout.skill_name)

    return (
        <Card size="sm" className="p-0" data-attr="inbox-space-scout-card">
            <div className="flex min-w-0 items-center">
                <LinkPrimitive
                    to={scoutUrl}
                    className={cn(
                        'flex min-w-0 flex-1 flex-col gap-1 px-4 py-3 text-card-foreground no-underline transition-colors hover:bg-fill-hover focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-inset focus-visible:ring-ring',
                        !scout.enabled && 'opacity-75'
                    )}
                    data-attr="inbox-space-scout-row"
                >
                    <div className="flex min-w-0 flex-wrap items-center gap-2">
                        <Text
                            size="sm"
                            weight="medium"
                            render={<span />}
                            className="min-w-0 truncate text-card-foreground"
                        >
                            {name}
                        </Text>
                        <Badge variant={status.variant} data-attr="inbox-space-scout-status">
                            {status.label}
                        </Badge>
                    </div>
                    <div className="flex min-w-0 flex-wrap items-center gap-x-3 gap-y-0.5 text-xs text-muted-foreground">
                        <span data-attr="inbox-space-scout-schedule">
                            <span>{cadence}</span>
                            {timezoneLabel && <span>{` (${timezoneLabel})`}</span>}
                        </span>
                        {latestRun ? (
                            <>
                                {lastRunAt && (
                                    <span
                                        className="inline-flex items-center gap-x-1"
                                        data-attr="inbox-space-scout-last-run"
                                    >
                                        <span>Last run</span>
                                        <span translate="no">
                                            <TZLabel time={lastRunAt} showPopover={false} />
                                        </span>
                                    </span>
                                )}
                                {lastRunOutcome && lastRunOutcomeText && (
                                    <span
                                        className={scoutRunOutcomeToneClass(lastRunOutcome)}
                                        data-attr="inbox-space-scout-last-outcome"
                                    >
                                        {lastRunOutcomeText}
                                    </span>
                                )}
                                {runHistoryFailed && (
                                    <span
                                        className="text-destructive-foreground"
                                        data-attr="inbox-space-scout-runs-error"
                                    >
                                        Couldn’t refresh run history
                                    </span>
                                )}
                            </>
                        ) : emptyRunHistoryLabel ? (
                            <span
                                data-attr="inbox-space-scout-last-run"
                                aria-label={runHistoryState === 'loading' ? 'Loading run history' : undefined}
                            >
                                {emptyRunHistoryLabel}
                            </span>
                        ) : null}
                    </div>
                </LinkPrimitive>
                <div className="shrink-0 pr-2">
                    <DropdownMenu>
                        <DropdownMenuTrigger
                            render={
                                <Button
                                    type="button"
                                    size="icon-sm"
                                    variant="default"
                                    aria-label={`Actions for ${name}`}
                                    tooltip="Actions"
                                    data-attr="inbox-space-scout-row-actions"
                                />
                            }
                        >
                            <IconEllipsis />
                        </DropdownMenuTrigger>
                        <DropdownMenuContent align="end">
                            <DropdownMenuItem
                                onClick={() => router.actions.push(scoutUrl)}
                                data-attr="inbox-space-scout-open"
                            >
                                <IconArrowUpRight />
                                Open scout
                            </DropdownMenuItem>
                            <DropdownMenuSeparator />
                            <DropdownMenuItem
                                variant="destructive"
                                onClick={() => onRequestDetach(scout)}
                                data-attr="inbox-space-scout-remove"
                            >
                                <IconX />
                                Remove from space
                            </DropdownMenuItem>
                        </DropdownMenuContent>
                    </DropdownMenu>
                </div>
            </div>
        </Card>
    )
}
