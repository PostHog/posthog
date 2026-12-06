import posthog from 'posthog-js'

import { NewSurvey, SURVEY_CREATED_SOURCE } from 'scenes/surveys/constants'

import { MultipleSurveyQuestion, Survey, SurveyQuestionType } from '~/types'

import type { SnapshotUnavailableReasonEnumApi } from 'products/surveys/frontend/generated/api.schemas'

type SurveyConfigurationProperties = {
    events_count: number | undefined
    recurring_survey_iteration_count: number
    recurring_survey_iteration_interval: number
    shuffle_questions_enabled: boolean
    shuffle_question_options_enabled_count: number
    has_branching_logic: boolean
    has_partial_responses: Survey['enable_partial_responses']
    skipping_submit_button: boolean
    hiding_link_question_button: boolean
}

type SurveyCreationSource = 'form_builder' | 'full_editor' | 'llm_analytics' | 'quick_create' | 'template' | 'wizard'

type SurveyCreatedProperties = SurveyConfigurationProperties & {
    source: 'web'
    name: Survey['name']
    id: Survey['id']
    survey_type: Survey['type']
    questions_length: number
    question_types: SurveyQuestionType[]
    is_duplicate: boolean
    creation_source: SurveyCreationSource
    created_from: SURVEY_CREATED_SOURCE | undefined
    linked_insight_id: Survey['linked_insight_id']
}

function getSurveyConfigurationProperties(survey: Survey): SurveyConfigurationProperties {
    const questionsWithShuffledOptions = survey.questions.filter((question) => {
        return question.hasOwnProperty('shuffleOptions') && (question as MultipleSurveyQuestion).shuffleOptions
    })

    return {
        events_count: survey.conditions?.events?.values.length,
        recurring_survey_iteration_count: survey.iteration_count == undefined ? 0 : survey.iteration_count,
        recurring_survey_iteration_interval:
            survey.iteration_frequency_days == undefined ? 0 : survey.iteration_frequency_days,
        shuffle_questions_enabled: !!survey.appearance?.shuffleQuestions,
        shuffle_question_options_enabled_count: questionsWithShuffledOptions.length,
        has_branching_logic: survey.questions.some(
            (question) => question.branching && Object.keys(question.branching).length > 0
        ),
        has_partial_responses: survey.enable_partial_responses,
        skipping_submit_button: survey.questions.some((question) => {
            if (
                question.type === SurveyQuestionType.SingleChoice ||
                question.type === SurveyQuestionType.MultipleChoice
            ) {
                return question.skipSubmitButton
            }
            return false
        }),
        hiding_link_question_button: survey.questions.some(
            (question) => question.type === SurveyQuestionType.Link && !!question.skipSubmitButton
        ),
    }
}

function getSurveyCreatedProperties(
    survey: Survey,
    isDuplicate?: boolean,
    creationSource?: SurveyCreationSource,
    createdFrom?: SURVEY_CREATED_SOURCE
): SurveyCreatedProperties {
    return {
        // The web app is the only place this event is emitted from — there is no backend
        // equivalent — so stamping the surface here is what puts surveys in a `source`
        // breakdown at all, rather than showing up as unattributed.
        source: 'web',
        name: survey.name,
        id: survey.id,
        survey_type: survey.type,
        questions_length: survey.questions.length,
        question_types: survey.questions.map((question) => question.type),
        is_duplicate: isDuplicate ?? false,
        creation_source: creationSource ?? 'full_editor',
        created_from: createdFrom,
        linked_insight_id: survey.linked_insight_id,
        ...getSurveyConfigurationProperties(survey),
    }
}

export function reportSurveyEdited(survey: Survey): void {
    posthog.capture('survey edited', {
        name: survey.name,
        id: survey.id,
        created_at: survey.created_at,
        start_date: survey.start_date,
        ...getSurveyConfigurationProperties(survey),
    })
}

export function reportSurveyCreated(
    survey: Survey,
    isDuplicate?: boolean,
    creationSource?: SurveyCreationSource,
    createdFrom?: SURVEY_CREATED_SOURCE
): void {
    posthog.capture('survey created', getSurveyCreatedProperties(survey, isDuplicate, creationSource, createdFrom))
}

export type SiteThemeCardState = 'available' | 'not_on_site' | 'replay_off'
export type SiteThemeOutcome = 'suggested' | SnapshotUnavailableReasonEnumApi | 'unreadable' | 'gave_up'

// The team appearance settings and a new survey pass an unsaved survey; $pathname tells them apart.
export function reportSurveyThemeSelected(survey: Survey | NewSurvey, themeId: string): void {
    posthog.capture('survey theme selected', { survey_id: survey.id === 'new' ? null : survey.id, theme_id: themeId })
}

export function reportSiteThemeCardViewed(surveyId: string, state: SiteThemeCardState): void {
    posthog.capture('survey site theme card viewed', { survey_id: surveyId, card_state: state })
}

export function reportSiteThemeReplayLinkClicked(surveyId: string): void {
    posthog.capture('survey site theme replay link clicked', { survey_id: surveyId })
}

export function reportSiteThemeRequested(surveyId: string): void {
    posthog.capture('survey site theme requested', { survey_id: surveyId })
}

export function reportSiteThemeLoaded(surveyId: string, outcome: SiteThemeOutcome): void {
    posthog.capture('survey site theme loaded', { survey_id: surveyId, outcome })
}
