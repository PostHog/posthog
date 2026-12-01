import { useValues } from 'kea'
import posthog from 'posthog-js'
import { useEffect, useState } from 'react'

import { IconThumbsDown, IconThumbsDownFilled, IconThumbsUp, IconThumbsUpFilled } from '@posthog/icons'
import { LemonBanner, LemonButton, LemonTextArea } from '@posthog/lemon-ui'

import { lemonBannerLogic } from 'lib/lemon-ui/LemonBanner/lemonBannerLogic'
import { uuid } from 'lib/utils/dom'

import { SurveyEventName, SurveyEventProperties } from '~/types'

import { captureSurveyResponse } from './surveyResponseCapture'

type Rating = 'useful' | 'needs improvement'

const SURVEY_RESPONSES: Record<Rating, string> = {
    useful: 'Useful',
    'needs improvement': 'Needs improvement',
}

export interface FeaturePreviewFeedbackBannerProps {
    surveyId: string
    ratingQuestionId: string
    feedbackQuestionId: string
    surface: string
    dismissKey: string
    prompt: string
    feedbackTitle: string
    feedbackPlaceholder: string
    className?: string
    'data-attr'?: string
}

export function FeaturePreviewFeedbackBanner({
    surveyId,
    ratingQuestionId,
    feedbackQuestionId,
    surface,
    dismissKey,
    prompt,
    feedbackTitle,
    feedbackPlaceholder,
    className = 'm-2',
    'data-attr': dataAttr,
}: FeaturePreviewFeedbackBannerProps): JSX.Element {
    const [rating, setRating] = useState<Rating | null>(null)
    const [submissionId, setSubmissionId] = useState<string | null>(null)
    const [feedbackText, setFeedbackText] = useState('')
    const [feedbackOpen, setFeedbackOpen] = useState(false)
    const [feedbackSent, setFeedbackSent] = useState(false)
    const { isDismissed } = useValues(lemonBannerLogic({ dismissKey }))

    useEffect(() => {
        if (isDismissed) {
            return
        }
        posthog.capture(SurveyEventName.SHOWN, {
            [SurveyEventProperties.SURVEY_ID]: surveyId,
            feedback_surface: surface,
        })
    }, [surveyId, surface, isDismissed])

    const ratePreview = (nextRating: Rating): void => {
        if (rating) {
            return
        }

        const nextSubmissionId = uuid()
        const response = SURVEY_RESPONSES[nextRating]

        setRating(nextRating)
        setSubmissionId(nextSubmissionId)
        setFeedbackOpen(true)
        captureSurveyResponse({
            surveyId,
            submissionId: nextSubmissionId,
            completed: false,
            answers: [{ questionIndex: 0, questionId: ratingQuestionId, value: response }],
            surface,
        })
    }

    const submitFeedback = (): void => {
        const feedback = feedbackText.trim()
        if (!feedback || !submissionId) {
            return
        }

        captureSurveyResponse({
            surveyId,
            submissionId,
            completed: true,
            answers: [{ questionIndex: 1, questionId: feedbackQuestionId, value: feedback }],
            surface,
        })
        setFeedbackOpen(false)
        setFeedbackSent(true)
        setFeedbackText('')
    }

    return (
        <LemonBanner type="info" dismissKey={dismissKey} className={className}>
            <div className="flex flex-col gap-2">
                <div className="flex flex-wrap items-center justify-between gap-2">
                    <div className="text-secondary">
                        {feedbackSent ? 'Thanks for the feedback.' : rating ? 'Thanks, your rating is saved.' : prompt}
                    </div>
                    <div className="flex items-center gap-1">
                        <LemonButton
                            type={rating === 'useful' ? 'primary' : 'secondary'}
                            size="xsmall"
                            icon={rating === 'useful' ? <IconThumbsUpFilled /> : <IconThumbsUp />}
                            tooltip="This is useful"
                            disabled={!!rating}
                            onClick={() => ratePreview('useful')}
                            data-attr={dataAttr ? `${dataAttr}-thumbs-up` : undefined}
                        />
                        <LemonButton
                            type={rating === 'needs improvement' ? 'primary' : 'secondary'}
                            size="xsmall"
                            icon={rating === 'needs improvement' ? <IconThumbsDownFilled /> : <IconThumbsDown />}
                            tooltip="Needs improvement"
                            disabled={!!rating}
                            onClick={() => ratePreview('needs improvement')}
                            data-attr={dataAttr ? `${dataAttr}-thumbs-down` : undefined}
                        />
                    </div>
                </div>
                {feedbackOpen ? (
                    <div className="flex flex-col gap-2" data-attr={dataAttr ? `${dataAttr}-feedback` : undefined}>
                        <div>
                            <div className="font-semibold">{feedbackTitle}</div>
                            <div className="text-secondary">What would make this better?</div>
                        </div>
                        <LemonTextArea
                            value={feedbackText}
                            onChange={setFeedbackText}
                            placeholder={feedbackPlaceholder}
                            minRows={3}
                            autoFocus
                            data-attr={dataAttr ? `${dataAttr}-feedback-text` : undefined}
                        />
                        <div className="flex justify-end gap-2">
                            <LemonButton type="secondary" size="small" onClick={() => setFeedbackOpen(false)}>
                                Not now
                            </LemonButton>
                            <LemonButton
                                type="primary"
                                size="small"
                                disabled={!feedbackText.trim()}
                                onClick={submitFeedback}
                            >
                                Send feedback
                            </LemonButton>
                        </div>
                    </div>
                ) : null}
            </div>
        </LemonBanner>
    )
}
