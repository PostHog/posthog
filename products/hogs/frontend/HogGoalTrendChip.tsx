import './hogGoalTrend.scss'

import { useState } from 'react'

import { IconArrowRight, IconArrowUpRight, IconGraph, IconSearch } from '@posthog/icons'
import { Badge, Button, Popover, PopoverContent, PopoverTrigger } from '@posthog/quill'

import { LinkPrimitive } from 'lib/lemon-ui/Link'
import { urls } from 'scenes/urls'

import type { InsightShortId } from '~/types'

import type { HogGoalApi, HogGoalTrendApi, HogPendingGoalResearchApi } from './generated/api.schemas'
import {
    DIRECTION_LABELS,
    PERIOD_LABELS,
    canAcceptBaseline,
    flatText,
    goalValue,
    latestLabel,
    normalRange,
    researchReason,
    trendHeadline,
    trendLabel,
    windowLabel,
} from './hogGoalTrend'
import { HogTime } from './HogTime'

const BADGE_VARIANTS = {
    better: 'success',
    worse: 'destructive',
    flat: 'default',
    learning: 'default',
    unknown: 'default',
} as const

type Movement = 'up' | 'down' | 'none'

function movement(goal: HogGoalApi, trend: HogGoalTrendApi): Movement {
    const center = goal.baseline?.center
    if (trend.state === 'flat' || trend.value === null || center === undefined || trend.value === center) {
        return 'none'
    }
    return trend.value > center ? 'up' : 'down'
}

function trendSummary(goal: HogGoalApi, trend: HogGoalTrendApi): string {
    if (trend.state === 'learning') {
        return 'The Hog needs more complete periods before it can compare.'
    }
    if (trend.state === 'unknown') {
        return trend.reason || 'This insight cannot be compared yet.'
    }
    return `${DIRECTION_LABELS[goal.better_when]}.`
}

export function HogGoalTrendChip({
    goal,
    research,
    onAccept,
}: {
    goal: HogGoalApi
    research?: HogPendingGoalResearchApi | null
    onAccept?: () => void
}): JSX.Element | null {
    const [open, setOpen] = useState(false)
    const { trend } = goal
    if (!trend) {
        return null
    }
    const moved = movement(goal, trend)
    const compared = trend.state !== 'learning' && trend.state !== 'unknown'
    const Arrow = moved === 'none' ? IconArrowRight : IconArrowUpRight
    const normal = normalRange(goal)
    const flat = flatText(goal)
    const accept = onAccept && canAcceptBaseline(goal)
    return (
        <Popover open={open} onOpenChange={setOpen}>
            <PopoverTrigger
                openOnHover
                delay={200}
                closeDelay={150}
                render={
                    <Badge
                        variant={BADGE_VARIANTS[trend.state]}
                        className="HogsGoalTrend"
                        data-state={trend.state}
                        data-movement={moved}
                        data-attr="hogs-goal-trend"
                        render={<button type="button" />}
                    />
                }
            >
                {compared && <Arrow />}
                {trendLabel(trend)}
            </PopoverTrigger>
            <PopoverContent side="bottom" align="end" className="HogsGoalTrendCard">
                <header>
                    <p className="HogsGoalTrendCard__title" data-state={trend.state} data-movement={moved}>
                        {compared && <Arrow />}
                        {trendHeadline(trend)}
                    </p>
                    <p className="HogsGoalTrendCard__summary">{trendSummary(goal, trend)}</p>
                </header>
                {(trend.value !== null || normal) && (
                    <dl className="HogsGoalTrendCard__numbers">
                        {trend.value !== null && (
                            <div>
                                <dt>
                                    {latestLabel(goal.rhythm.period)}
                                    {trend.window && <small>{windowLabel(trend.window, goal.rhythm.period)}</small>}
                                </dt>
                                <dd>{goalValue(goal, trend.value)}</dd>
                            </div>
                        )}
                        {normal && (
                            <>
                                <div>
                                    <dt>Normal level</dt>
                                    <dd>{normal.level}</dd>
                                </div>
                                <div>
                                    <dt>Normal range</dt>
                                    <dd>{normal.range}</dd>
                                </div>
                            </>
                        )}
                    </dl>
                )}
                {(flat || research || goal.baseline_requested) && (
                    <div className="HogsGoalTrendCard__notes">
                        {flat && <p>{flat}</p>}
                        {research && (
                            <p data-attr="hogs-goal-research-due">
                                <IconSearch />
                                <span>{researchReason(research)} It has not started yet.</span>
                            </p>
                        )}
                        {goal.baseline_requested && <p>The Hog will learn a new normal range on its next check.</p>}
                    </div>
                )}
                <p className="HogsGoalTrendCard__meta">
                    Checked <HogTime time={trend.checked_at} popover={false} /> ·{' '}
                    {PERIOD_LABELS[goal.rhythm.period].toLowerCase()}
                    {!compared && ` · ${DIRECTION_LABELS[goal.better_when]}`}
                </p>
                <footer className="HogsGoalTrendCard__links">
                    <LinkPrimitive
                        to={urls.insightView(goal.insight.short_id as InsightShortId)}
                        data-attr="hogs-goal-trend-insight"
                    >
                        <IconGraph />
                        {goal.insight.name}
                    </LinkPrimitive>
                    {accept && (
                        <Button
                            size="sm"
                            variant="outline"
                            className="HogsGoalTrendCard__accept"
                            data-attr="hogs-goal-trend-accept"
                            onClick={() => {
                                setOpen(false)
                                onAccept()
                            }}
                        >
                            Accept as the new normal
                        </Button>
                    )}
                </footer>
            </PopoverContent>
        </Popover>
    )
}
