import posthog from 'posthog-js'

import { getSurveyIdBasedResponseKey, getSurveyResponseKey } from 'scenes/surveys/utils'

import { SurveyEventName, SurveyEventProperties } from '~/types'

export interface SurveyAnswer {
    questionIndex: number
    questionId: string
    value: string
}

export interface SurveyResponseCapture {
    surveyId: string
    submissionId: string
    completed: boolean
    answers: SurveyAnswer[]
    surface: string
}

export function captureSurveyResponse({
    surveyId,
    submissionId,
    completed,
    answers,
    surface,
}: SurveyResponseCapture): void {
    const responses = Object.fromEntries(
        answers.flatMap(({ questionIndex, questionId, value }) => [
            [getSurveyResponseKey(questionIndex), value],
            [getSurveyIdBasedResponseKey(questionId), value],
        ])
    )
    posthog.capture(SurveyEventName.SENT, {
        [SurveyEventProperties.SURVEY_ID]: surveyId,
        [SurveyEventProperties.SURVEY_SUBMISSION_ID]: submissionId,
        [SurveyEventProperties.SURVEY_COMPLETED]: completed,
        ...responses,
        feedback_surface: surface,
    })
}
