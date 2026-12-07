import './hogKnowledge.scss'

import { IconEllipsis, IconGraph, IconSearch } from '@posthog/icons'
import {
    Button,
    DropdownMenu,
    DropdownMenuContent,
    DropdownMenuItem,
    DropdownMenuSeparator,
    DropdownMenuTrigger,
} from '@posthog/quill'

import { LinkPrimitive } from 'lib/lemon-ui/Link'
import { urls } from 'scenes/urls'

import type { InsightShortId } from '~/types'

import type { HogCommandApi, HogGoalApi, HogPendingGoalResearchApi } from './generated/api.schemas'
import { PERIOD_LABELS, canAcceptBaseline, rhythmText, suggestedRhythm } from './hogGoalTrend'
import { HogGoalTrendChip } from './HogGoalTrendChip'

export function HogGoalRow({
    goal,
    research,
    selected,
    busy,
    onSelect,
    onEdit,
    onAccept,
    onRemove,
    onCommand,
}: {
    goal: HogGoalApi
    research: HogPendingGoalResearchApi | null
    selected: boolean
    busy: boolean
    onSelect: () => void
    onEdit: () => void
    onAccept: () => void
    onRemove: () => void
    onCommand: (command: HogCommandApi) => void
}): JSX.Element {
    const suggestion = suggestedRhythm(goal)
    const isSecondary = goal.role === 'secondary'
    return (
        <div className="HogsGoal" id={`hogs-goal-${goal.id}`} data-role={goal.role}>
            <div className="HogsGoal__body">
                <button
                    type="button"
                    className="HogsGoal__main"
                    aria-pressed={selected}
                    data-attr="hogs-goal-select"
                    onClick={onSelect}
                >
                    <span>{goal.text}</span>
                </button>
                <span className="HogsGoal__measure">
                    <LinkPrimitive
                        className="HogsGoal__insight"
                        data-attr="hogs-goal-insight"
                        to={urls.insightView(goal.insight.short_id as InsightShortId)}
                    >
                        <IconGraph />
                        <span>{goal.insight.name}</span>
                    </LinkPrimitive>
                    <span>{rhythmText(goal.rhythm.period)}</span>
                    {research && (
                        <span className="HogsGoal__research" data-attr="hogs-goal-research-label">
                            <IconSearch />
                            Research is due
                        </span>
                    )}
                </span>
                {suggestion && (
                    <span className="HogsGoal__suggestion">
                        The data suggests checking {PERIOD_LABELS[suggestion].toLowerCase()}.
                        <Button
                            size="inline"
                            variant="link-muted"
                            className="HogsGoal__suggestionAction"
                            disabled={busy}
                            data-attr="hogs-goal-rhythm-suggestion"
                            onClick={() => onCommand({ kind: 'SetGoalRhythm', goal: goal.id, period: suggestion })}
                        >
                            Use {PERIOD_LABELS[suggestion].toLowerCase()}
                        </Button>
                    </span>
                )}
            </div>
            <HogGoalTrendChip goal={goal} research={research} onAccept={onAccept} />
            <DropdownMenu>
                <DropdownMenuTrigger
                    render={
                        <Button
                            size="icon-sm"
                            variant="link-muted"
                            className="HogsGoal__menu"
                            aria-label="Goal actions"
                            disabled={busy}
                            data-attr="hogs-goal-menu"
                        />
                    }
                >
                    <IconEllipsis />
                </DropdownMenuTrigger>
                <DropdownMenuContent align="end">
                    <DropdownMenuItem data-attr="hogs-goal-edit" onClick={onEdit}>
                        Edit goal
                    </DropdownMenuItem>
                    {isSecondary && (
                        <DropdownMenuItem
                            description="The current primary goal becomes secondary."
                            data-attr="hogs-goal-make-primary"
                            onClick={() => onCommand({ kind: 'SetGoalRole', goal: goal.id, role: 'primary' })}
                        >
                            Make primary goal
                        </DropdownMenuItem>
                    )}
                    {canAcceptBaseline(goal) && (
                        <DropdownMenuItem data-attr="hogs-goal-accept" onClick={onAccept}>
                            Accept as the new normal
                        </DropdownMenuItem>
                    )}
                    <DropdownMenuSeparator />
                    <DropdownMenuItem variant="destructive" data-attr="hogs-goal-remove" onClick={onRemove}>
                        Remove goal
                    </DropdownMenuItem>
                </DropdownMenuContent>
            </DropdownMenu>
        </div>
    )
}
