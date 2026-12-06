import type { SurveyQuestionInputSchemaApi } from '../generated/api.schemas'
import { ratingRange, toAnswerPayload, unansweredRequiredQuestions } from './answers'

const questions = [
    { id: 'day', type: 'single_choice', question: 'Which day?', choices: ['Monday', 'Friday'] },
    { id: 'topics', type: 'multiple_choice', question: 'Topics?', choices: ['Pay', 'Tools'], optional: true },
    { id: 'notes', type: 'open', question: 'Anything else?', optional: true },
] as SurveyQuestionInputSchemaApi[]

describe('members-only survey answers', () => {
    test.each([
        ['nothing answered', {}, ['day']],
        ['blank required answer', { day: '  ' }, ['day']],
        ['required answered', { day: 'Friday' }, []],
    ])('required questions: %s', (_name, answers, expected) => {
        expect(unansweredRequiredQuestions(questions, answers).map((question) => question.id)).toEqual(expected)
    })

    it('sends single answers in value, selections in values, and skips blank answers', () => {
        expect(toAnswerPayload(questions, { day: ' Friday ', topics: ['Pay', ''], notes: '   ' })).toEqual([
            { question_id: 'day', value: 'Friday' },
            { question_id: 'topics', values: ['Pay'] },
        ])
    })

    test.each([
        [5, [1, 2, 3, 4, 5]],
        [10, [0, 1, 2, 3, 4, 5, 6, 7, 8, 9, 10]],
        [undefined, [1, 2, 3, 4, 5]],
    ])('rating range for scale %s', (scale, expected) => {
        expect(ratingRange(scale)).toEqual(expected)
    })
})
