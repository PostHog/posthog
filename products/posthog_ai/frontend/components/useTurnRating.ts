import { useActions, useValues } from 'kea'
import { useState } from 'react'

import {
    type MessageRating,
    type MessageRatingOrNull,
    messageRatingsLogic,
    nextRating,
} from '../logics/messageRatingsLogic'
import { captureTurnFeedbackText, captureTurnRating } from '../utils/feedbackEvents'
import type { TurnRatingTarget } from './turnFeedbackTypes'

export type TurnFeedbackInputStatus = 'hidden' | 'pending' | 'submitted'

export function useTurnRating({ sessionId, turnIndex, run, traceId }: TurnRatingTarget): {
    rating: MessageRatingOrNull
    submitRating: (clicked: MessageRating) => void
    feedback: string
    setFeedback: (feedback: string) => void
    feedbackInputStatus: TurnFeedbackInputStatus
    closeFeedback: () => void
    submitFeedback: () => void
} {
    const { ratingForKey } = useValues(messageRatingsLogic)
    const { setRating, clearRating } = useActions(messageRatingsLogic)
    // A trace id names one turn however the thread numbers its turns, so a stored rating stays on its answer.
    const ratingKey = traceId ?? `${sessionId}:turn-${turnIndex}`
    const rating = ratingForKey(ratingKey)
    const [feedback, setFeedback] = useState<string>('')
    const [feedbackInputStatus, setFeedbackInputStatus] = useState<TurnFeedbackInputStatus>('hidden')

    return {
        rating,
        submitRating: (clicked) => {
            const newRating = nextRating(rating, clicked)
            if (newRating) {
                setRating({ key: ratingKey, rating: newRating })
            } else {
                clearRating({ key: ratingKey })
            }
            captureTurnRating(sessionId, traceId ?? null, newRating ?? 'none', rating ?? 'none', turnIndex, run)
            // Text already submitted stays sent. Only the unsent draft is dropped.
            setFeedback('')
            setFeedbackInputStatus(newRating === 'bad' ? 'pending' : 'hidden')
        },
        feedback,
        setFeedback,
        feedbackInputStatus,
        closeFeedback: () => setFeedbackInputStatus('hidden'),
        submitFeedback: () => {
            if (!feedback) {
                return // Input is empty
            }
            captureTurnFeedbackText(sessionId, traceId ?? null, feedback, turnIndex, run)
            setFeedbackInputStatus('submitted')
        },
    }
}
