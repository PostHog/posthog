import './hogGoalTrend.scss'

import { IconArrowRight, IconArrowUpRight, IconGraph, IconListCheck } from '@posthog/icons'
import { Badge, Popover, PopoverContent, PopoverTrigger } from '@posthog/quill'

import { LinkPrimitive } from 'lib/lemon-ui/Link'
import { urls } from 'scenes/urls'

import type { InsightShortId } from '~/types'

import type { HogGoalApi, HogGoalTrendApi, HogTaskApi } from './generated/api.schemas'
import {
    DIRECTION_LABELS,
    periodLabels,
    trendChange,
    trendHeadline,
    trendLabel,
    trendMovement,
    trendValue,
} from './hogGoalTrend'
import { hogUrl } from './hogSections'
import { HogTime } from './HogTime'

const BADGE_VARIANTS = {
    better: 'success',
    worse: 'destructive',
    flat: 'default',
    unknown: 'default',
} as const

function trendSummary(goal: HogGoalApi, trend: HogGoalTrendApi): string {
    if (trend.direction === 'unknown') {
        return trend.reason || 'Not enough data yet.'
    }
    return [trendChange(trend), DIRECTION_LABELS[goal.better_when]].filter(Boolean).join('. ') + '.'
}

export function HogGoalTrendChip({
    goal,
    hog,
    investigation,
}: {
    goal: HogGoalApi
    hog: string
    investigation?: HogTaskApi | null
}): JSX.Element | null {
    const { trend } = goal
    if (!trend) {
        return null
    }
    const known = trend.direction !== 'unknown'
    const movement = trend.direction === 'flat' ? 'none' : trendMovement(trend)
    const Movement = movement === 'none' ? IconArrowRight : IconArrowUpRight
    const periods = periodLabels(trend)
    const hasNumbers = trend.current !== null || trend.previous !== null
    return (
        <Popover>
            <PopoverTrigger
                openOnHover
                delay={200}
                closeDelay={150}
                render={
                    <Badge
                        variant={BADGE_VARIANTS[trend.direction]}
                        className="HogsGoalTrend"
                        data-direction={trend.direction}
                        data-movement={movement}
                        data-attr="hogs-goal-trend"
                        render={<button type="button" />}
                    />
                }
            >
                {known && <Movement />}
                {trendLabel(trend)}
            </PopoverTrigger>
            <PopoverContent side="bottom" align="end" className="HogsGoalTrendCard">
                <header>
                    <p className="HogsGoalTrendCard__title" data-direction={trend.direction} data-movement={movement}>
                        {known && <Movement />}
                        {trendHeadline(trend)}
                    </p>
                    <p className="HogsGoalTrendCard__summary">{trendSummary(goal, trend)}</p>
                </header>
                {hasNumbers && (
                    <dl className="HogsGoalTrendCard__numbers">
                        <div>
                            <dt>{periods.current}</dt>
                            <dd>{trendValue(trend, trend.current)}</dd>
                        </div>
                        <div>
                            <dt>{periods.previous}</dt>
                            <dd>{trendValue(trend, trend.previous)}</dd>
                        </div>
                    </dl>
                )}
                <p className="HogsGoalTrendCard__meta">
                    Checked <HogTime time={trend.checked_at} popover={false} />
                    {!known && ` · ${DIRECTION_LABELS[goal.better_when]}`}
                </p>
                <footer className="HogsGoalTrendCard__links">
                    {goal.insight && (
                        <LinkPrimitive
                            to={urls.insightView(goal.insight.short_id as InsightShortId)}
                            data-attr="hogs-goal-trend-insight"
                        >
                            <IconGraph />
                            {goal.insight.name}
                        </LinkPrimitive>
                    )}
                    {investigation && (
                        <LinkPrimitive
                            to={hogUrl(hog, 'tasks', investigation.id)}
                            data-attr="hogs-goal-trend-investigation"
                        >
                            <IconListCheck />
                            {investigation.title}
                        </LinkPrimitive>
                    )}
                </footer>
            </PopoverContent>
        </Popover>
    )
}
