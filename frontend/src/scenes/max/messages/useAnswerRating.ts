import { useActions, useValues } from 'kea'
import posthog from 'posthog-js'
import { useState } from 'react'

import { preflightLogic } from 'lib/logic/preflightLogic'
import { urls } from 'scenes/urls'
import { userLogic } from 'scenes/userLogic'

import { Region } from '~/types'

import {
    type MessageRating,
    type MessageRatingOrNull,
    messageRatingsLogic,
    nextRating,
} from 'products/posthog_ai/frontend/api/logics'

import { maxThreadLogic } from '../maxThreadLogic'
import { useTraceId } from '../TraceIdContext'

/**
 * The rating and free-text feedback of one LangGraph answer, keyed by its trace. Both skins of
 * `SuccessActions` read it, so the `$ai_metric` and `$ai_feedback` events stay the same whichever is on.
 */
export function useAnswerRating(): {
    traceId: string | null
    rating: MessageRatingOrNull
    submitRating: (clicked: MessageRating) => void
    feedback: string
    setFeedback: (feedback: string) => void
    feedbackInputStatus: 'hidden' | 'pending' | 'submitted'
    closeFeedback: () => void
    submitFeedback: () => void
    traceUrl: string | null
} {
    const { traceId: logicTraceId } = useValues(maxThreadLogic)
    const { ratingForKey } = useValues(messageRatingsLogic)
    const { setRating, clearRating } = useActions(messageRatingsLogic)
    const { user } = useValues(userLogic)
    const { isDev, preflight } = useValues(preflightLogic)
    const contextTraceId = useTraceId()

    // Use the context trace_id if available (for reloaded conversations), otherwise fall back to logic's traceId
    const traceId = contextTraceId || logicTraceId

    const rating = ratingForKey(traceId)
    const [feedback, setFeedback] = useState<string>('')
    const [feedbackInputStatus, setFeedbackInputStatus] = useState<'hidden' | 'pending' | 'submitted'>('hidden')

    function submitRating(clicked: MessageRating): void {
        if (!traceId) {
            return
        }
        const newRating = nextRating(rating, clicked)
        if (newRating) {
            setRating({ key: traceId, rating: newRating })
        } else {
            clearRating({ key: traceId })
        }
        // `captureTraceMetric` can't send `previous_rating`, so this sends the same `$ai_metric` shape directly.
        posthog.capture('$ai_metric', {
            $ai_trace_id: traceId,
            $ai_metric_name: 'quality',
            $ai_metric_value: newRating ?? 'none',
            previous_rating: rating ?? 'none',
        })
        // Text already submitted stays sent. Only the unsent draft is dropped.
        setFeedback('')
        setFeedbackInputStatus(newRating === 'bad' ? 'pending' : 'hidden')
    }

    function submitFeedback(): void {
        if (!feedback || !traceId) {
            return // Input is empty
        }
        posthog.captureTraceFeedback(traceId, feedback)
        setFeedbackInputStatus('submitted')
    }

    const traceUrl =
        (user?.is_staff || isDev) && traceId
            ? `${preflight?.region === Region.EU ? 'https://us.posthog.com/project/2' : ''}${urls.aiObservabilityTrace(traceId)}`
            : null

    return {
        traceId,
        rating,
        submitRating,
        feedback,
        setFeedback,
        feedbackInputStatus,
        closeFeedback: () => setFeedbackInputStatus('hidden'),
        submitFeedback,
        traceUrl,
    }
}
