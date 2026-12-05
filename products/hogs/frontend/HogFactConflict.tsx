import './hogKnowledge.scss'

import {
    Button,
    Card,
    CardAction,
    CardContent,
    CardDescription,
    CardFooter,
    CardHeader,
    CardTitle,
} from '@posthog/quill'

import { LinkPrimitive } from 'lib/lemon-ui/Link'

import type { HogFactApi } from './generated/api.schemas'
import type { FactChoice, FactReview } from './hogFactReviews'
import { hogUrl } from './hogSections'
import { HogTime } from './HogTime'

const withdrawals = new Set(['KeepDependent', 'RetireDependent'])
const footerLabels: Record<string, string> = {
    KeepBoth: 'Keep both',
    KeepDependent: 'Keep it',
    RetireDependent: 'Retire it',
}

function rowChoice(choices: FactChoice[], id: string): FactChoice | undefined {
    return choices.find(
        (choice) =>
            (choice.resolution === 'KeepChanged' && choice.changed === id) ||
            (choice.resolution === 'KeepExisting' && choice.other === id)
    )
}

function roleLabel(choices: FactChoice[], id: string): string {
    if (choices.some((choice) => withdrawals.has(choice.resolution) && choice.other === id)) {
        return 'Relies on a removed fact'
    }
    if (choices.some((choice) => choice.changed === id)) {
        return 'New'
    }
    return choices.some((choice) => choice.other === id) ? 'Older' : ''
}

export function HogFactConflict({
    review,
    facts,
    hog,
    highlight,
    answerable,
    openable,
    busy,
    onAnswer,
}: {
    review: FactReview
    facts: HogFactApi[]
    hog: string
    highlight?: string | null
    answerable: boolean
    openable: boolean
    busy: boolean
    onAnswer: (choice: FactChoice) => void
}): JSX.Element {
    const pair = review.choices.some((choice) => !withdrawals.has(choice.resolution))
    const queued = review.status === 'queued'
    const footer = answerable ? review.choices.filter((choice) => footerLabels[choice.resolution]) : []
    const title = queued ? 'Waiting for review' : pair ? 'These facts disagree' : 'Check this fact'
    const description = [
        queued
            ? 'Another question in this thread comes first.'
            : pair
              ? 'Keep the one that’s right, or keep both.'
              : review.reason,
        review.archived && 'The thread is archived.',
    ]
        .filter(Boolean)
        .join(' ')
    return (
        <Card size="sm" flush className="HogsFactConflict" data-status={review.status}>
            <CardHeader>
                <CardTitle>{title}</CardTitle>
                <CardDescription>{description}</CardDescription>
                {openable && (
                    <CardAction>
                        <Button
                            size="sm"
                            variant="link-muted"
                            nativeButton={false}
                            data-attr="hogs-fact-review-open"
                            render={<LinkPrimitive to={hogUrl(hog, 'needs', review.thread)} />}
                        >
                            {queued ? 'Open thread' : 'Open in Needs you'}
                        </Button>
                    </CardAction>
                )}
            </CardHeader>
            <CardContent>
                {facts.map((fact) => {
                    const choice = answerable ? rowChoice(review.choices, fact.id) : undefined
                    const role = roleLabel(review.choices, fact.id)
                    return (
                        <div
                            key={fact.id}
                            id={`hogs-fact-${fact.id}`}
                            className="HogsFactConflict__row"
                            data-selected={fact.id === highlight ? '' : undefined}
                        >
                            <span className="HogsFactConflict__fact">
                                <span className="HogsKnowledgeRow__text">{fact.text}</span>
                                <span className="HogsKnowledgeRow__meta">
                                    {role && `${role} · `}
                                    <HogTime time={fact.provenance.at} />
                                </span>
                            </span>
                            {choice && (
                                <Button
                                    size="sm"
                                    variant="outline"
                                    data-attr="hogs-fact-conflict-keep"
                                    disabled={busy}
                                    onClick={() => onAnswer(choice)}
                                >
                                    Keep this
                                </Button>
                            )}
                        </div>
                    )
                })}
            </CardContent>
            {footer.length > 0 && (
                <CardFooter className="HogsFactConflict__footer">
                    {footer.map((choice) => (
                        <Button
                            key={choice.resolution}
                            size="sm"
                            variant="outline"
                            data-attr="hogs-fact-conflict-choice"
                            disabled={busy}
                            onClick={() => onAnswer(choice)}
                        >
                            {footerLabels[choice.resolution]}
                        </Button>
                    ))}
                </CardFooter>
            )}
        </Card>
    )
}
