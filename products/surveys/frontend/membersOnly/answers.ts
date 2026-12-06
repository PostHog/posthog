import type { MemberResponseAnswerApi, SurveyQuestionInputSchemaApi } from '../generated/api.schemas'

export type DraftAnswer = string | string[]
export type DraftAnswers = Record<string, DraftAnswer>

export function isAnswered(answer: DraftAnswer | undefined): boolean {
    if (Array.isArray(answer)) {
        return answer.some((value) => value.trim().length > 0)
    }
    return (answer ?? '').trim().length > 0
}

export function unansweredRequiredQuestions(
    questions: SurveyQuestionInputSchemaApi[],
    answers: DraftAnswers
): SurveyQuestionInputSchemaApi[] {
    return questions.filter((question) => !question.optional && !isAnswered(answers[question.id ?? '']))
}

export function toAnswerPayload(
    questions: SurveyQuestionInputSchemaApi[],
    answers: DraftAnswers
): MemberResponseAnswerApi[] {
    const payload: MemberResponseAnswerApi[] = []
    for (const question of questions) {
        const questionId = question.id ?? ''
        const answer = answers[questionId]
        if (!isAnswered(answer)) {
            continue
        }
        if (Array.isArray(answer)) {
            payload.push({ question_id: questionId, values: answer.filter((value) => value.trim().length > 0) })
        } else {
            payload.push({ question_id: questionId, value: (answer ?? '').trim() })
        }
    }
    return payload
}

/** The lowest and highest rating of a question. A scale of 10 is the NPS scale, which starts at 0. */
export function ratingRange(scale: number | undefined): number[] {
    const top = scale ?? 5
    const start = top === 10 ? 0 : 1
    return Array.from({ length: top - start + 1 }, (_, index) => start + index)
}
