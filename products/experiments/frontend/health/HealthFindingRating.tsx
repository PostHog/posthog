import { useState } from 'react'

import { IconThumbsDown, IconThumbsDownFilled, IconThumbsUp, IconThumbsUpFilled } from '@posthog/icons'
import { LemonButton, LemonInput } from '@posthog/lemon-ui'

import type { ExperimentHealthFindingRating } from './experimentHealthFindingEvents'

// pinned: the `dataAttr` values are autocapture keys.
const RATING_BUTTONS = [
    {
        rating: 'up',
        label: 'Yes, this is right',
        icon: <IconThumbsUp />,
        ratedIcon: <IconThumbsUpFilled />,
        dataAttr: 'experiment-health-finding-rating-up',
    },
    {
        rating: 'down',
        label: 'No, this is wrong',
        icon: <IconThumbsDown />,
        ratedIcon: <IconThumbsDownFilled />,
        dataAttr: 'experiment-health-finding-rating-down',
    },
] as const

export function HealthFindingRating({
    onRate,
    onNoteSent,
}: {
    onRate: (rating: ExperimentHealthFindingRating) => void
    onNoteSent: (note: string) => void
}): JSX.Element {
    const [rating, setRating] = useState<ExperimentHealthFindingRating | null>(null)
    const [note, setNote] = useState('')
    const [noteSent, setNoteSent] = useState(false)
    const isAskingWhy = rating === 'down' && !noteSent

    const sendNote = (): void => {
        const trimmed = note.trim()
        if (trimmed) {
            onNoteSent(trimmed)
            setNoteSent(true)
        }
    }

    return (
        <div className="flex flex-col items-start gap-2" data-attr="experiment-health-finding-rating">
            <div className="flex items-center gap-3 text-xs text-secondary">
                <div className="flex items-center gap-1">
                    <span>Did we get this right?</span>
                    {RATING_BUTTONS.map((button) => {
                        const isSelected = rating === button.rating
                        return (
                            <LemonButton
                                key={button.rating}
                                type="tertiary"
                                size="xsmall"
                                icon={isSelected ? button.ratedIcon : button.icon}
                                aria-label={button.label}
                                aria-pressed={isSelected}
                                tooltip={button.label}
                                onClick={() => {
                                    if (!isSelected) {
                                        setRating(button.rating)
                                        onRate(button.rating)
                                    }
                                }}
                                data-attr={button.dataAttr}
                            />
                        )
                    })}
                </div>
                {rating && <span role="status">Thanks for your feedback</span>}
            </div>
            {isAskingWhy && (
                <div className="flex w-full max-w-md items-center gap-1.5">
                    <LemonInput
                        size="small"
                        fullWidth
                        autoFocus
                        placeholder="What did we get wrong? (optional)"
                        value={note}
                        onChange={setNote}
                        onPressEnter={sendNote}
                    />
                    <LemonButton
                        type="secondary"
                        size="small"
                        disabledReason={note.trim() ? undefined : 'Write a note first'}
                        onClick={sendNote}
                        data-attr="experiment-health-finding-feedback-send"
                    >
                        Send
                    </LemonButton>
                </div>
            )}
        </div>
    )
}
