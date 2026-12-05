import type { HogPendingQuestionApiSuggestionsItem, HogTopicStateApi } from './generated/api.schemas'
import { factReviews } from './hogFactReviews'
import { hogFact as fact, hogState, hogThread as thread } from './hogTestFixtures'

type Resolution = NonNullable<Exclude<HogPendingQuestionApiSuggestionsItem, string>['ResolveFacts']>['resolution']

const resolve = (
    changed: string,
    other: string,
    resolution: Resolution = 'KeepChanged'
): HogPendingQuestionApiSuggestionsItem => ({
    ResolveFacts: { changed, other, resolution },
})

const context = (
    facts: ReturnType<typeof fact>[],
    threads: ReturnType<typeof thread>[],
    extra: Partial<HogTopicStateApi> = {}
): HogTopicStateApi => hogState({ topic: { facts }, threads, ...extra })

const pair = [fact('new'), fact('old')]

const withdrawal = thread('t', {
    state: { NeedsYou: { reason: 'r', suggestions: [resolve('removed', 'old', 'RetireDependent')] } },
})

describe('factReviews', () => {
    test.each([
        {
            name: 'an active review marks both current facts',
            input: context(pair, [
                thread('t', {
                    state: {
                        NeedsYou: {
                            reason: 'r',
                            suggestions: [resolve('new', 'old'), resolve('new', 'old', 'KeepExisting'), 'Leave'],
                        },
                    },
                }),
            ]),
            expected: [['t', 'active', false, ['new', 'old']]],
        },
        {
            name: 'unrelated needs-you questions and settled threads mark nothing',
            input: context(pair, [
                thread('evidence', {
                    state: {
                        NeedsYou: {
                            reason: 'r',
                            suggestions: [{ AcceptEvidence: { message: 'm', fact: 'x' } }, 'Leave'],
                        },
                    },
                }),
                thread('handled', { state: 'Handled' }),
            ]),
            expected: [],
        },
        {
            name: 'a fact review behind another question is queued',
            input: context(pair, [
                thread('t', {
                    state: { NeedsYou: { reason: 'first', suggestions: ['Leave'] } },
                    pending_questions: [{ reason: 'second', summary: 's', suggestions: [resolve('new', 'old')] }],
                }),
            ]),
            expected: [['t', 'queued', false, ['new', 'old']]],
        },
        {
            name: 'an archived thread keeps active and queued fact reviews, flagged as archived',
            input: context(
                pair,
                [
                    thread('t', {
                        state: { NeedsYou: { reason: 'r', suggestions: [resolve('new', 'old')] } },
                        pending_questions: [{ reason: 'again', summary: 's', suggestions: [resolve('new', 'old')] }],
                    }),
                ],
                { archived_threads: ['t'] }
            ),
            expected: [
                ['t', 'active', true, ['new', 'old']],
                ['t', 'queued', true, ['new', 'old']],
            ],
        },
        {
            name: 'a review whose facts were superseded or are missing is stale',
            input: context(
                [fact('new'), fact('old', { superseded_by: 'new' })],
                [
                    thread('superseded', {
                        state: { NeedsYou: { reason: 'r', suggestions: [resolve('new', 'old')] } },
                    }),
                    thread('missing', { state: { NeedsYou: { reason: 'r', suggestions: [resolve('new', 'gone')] } } }),
                ]
            ),
            expected: [],
        },
        {
            name: 'a withdrawal review counts a fact removed only in history and marks the dependent fact',
            input: context([fact('old')], [withdrawal], {
                history: [
                    { at: '2026-12-01T00:00:00Z', kind: { FactAdded: 'removed' } },
                    { at: '2026-12-01T00:00:00Z', kind: { FactRemoved: 'removed' } },
                ],
            }),
            expected: [['t', 'active', false, ['old']]],
        },
        {
            name: 'a withdrawal review is stale when the removal was never recorded',
            input: context([fact('old')], [withdrawal], {
                history: [{ at: '2026-12-01T00:00:00Z', kind: { FactAdded: 'removed' } }],
                removed_facts: { removed: fact('removed') },
            }),
            expected: [],
        },
    ])('$name', ({ input, expected }) => {
        expect(
            factReviews(input).map((review) => [review.thread, review.status, review.archived, review.facts])
        ).toEqual(expected)
    })
})
