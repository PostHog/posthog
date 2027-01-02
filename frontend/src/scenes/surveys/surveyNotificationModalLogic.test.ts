import { NEW_SURVEY } from 'scenes/surveys/constants'

import { NodeKind } from '~/queries/schema/schema-general'
import {
    EventPropertyFilter,
    FilterLogicalOperator,
    HogFunctionType,
    PropertyFilterType,
    PropertyOperator,
    SurveyEventName,
    SurveyEventProperties,
    SurveyQuestionType,
    SurveyType,
    TeamType,
} from '~/types'

import {
    alignGlobalsWithNotificationFilter,
    appendQuestionToken,
    buildLastSurveyResponseQuery,
    buildTemplateGlobals,
    buildWebhookBodyTemplate,
    getDefaultSurveyMessage,
    mergeResponseFiltersIntoExistingFilters,
    remapSurveyResponseProperties,
} from './surveyNotificationModalLogic'
import { buildSurveyExampleInvocationGlobals, getSurveyNotificationFilters } from './utils'

describe('surveyNotificationModalLogic', () => {
    it('includes survey status text in the default notification message', () => {
        expect(
            getDefaultSurveyMessage([
                {
                    id: 'question-1',
                    question: 'What can we improve?',
                    type: SurveyQuestionType.Open,
                },
            ])
        ).toEqual(`*Survey update on {event.properties['$survey_name']}*
{event.event == 'survey dismissed' ? (event.properties['$survey_partially_completed'] ? 'Dismissed after a partial response' : 'Dismissed before completion') : 'Completed response'}
{person.name} · {person.properties.email}

*Responses*
- What can we improve?: {event.properties['$survey_response_question-1']}`)
    })

    it.each([
        ['a brace', 'Rate {product} from 1-5', 'Rate \\{product} from 1-5'],
        ['a backslash before a brace', 'Folder C:\\{name}', 'Folder C:\\\\\\{name}'],
    ])('keeps %s in a question label as literal template text', (_name, question, literal) => {
        const questions = [{ id: 'question-1', question, type: SurveyQuestionType.Open }]
        const answer = "{event.properties['$survey_response_question-1']}"

        expect(getDefaultSurveyMessage(questions)).toContain(`- ${literal}: ${answer}`)
        expect(buildWebhookBodyTemplate(questions).responses).toEqual([{ question: literal, answer }])
    })

    it.each([
        ['a dot', 'question.1', true],
        ['a hyphen', '0198-aaaa', true],
        ['a space', 'job title', false],
        ['a line break', 'a\nb', false],
        ['a single quote', "it's", false],
        ['a double quote', 'say"hi', false],
        ['a backtick', 'a`b', false],
        ['a backslash', 'a\\b', false],
        ['a brace', 'a{b', false],
    ])('decides the response token for a question id with %s', (_name, id, expected) => {
        const question = { id, question: 'Any thoughts?', type: SurveyQuestionType.Open }
        const answer = `{event.properties['$survey_response_${id}']}`

        expect(getDefaultSurveyMessage([question]).includes(answer)).toBe(expected)
        expect(appendQuestionToken('Hello', question, 0).includes(answer)).toBe(expected)
        expect(buildWebhookBodyTemplate([question]).responses).toHaveLength(expected ? 1 : 0)
    })

    it('keeps a label brace escaped when a copy drops a response token inside the label', () => {
        const message = getDefaultSurveyMessage([
            {
                id: 'source-a',
                question: "{event.properties['$survey_response_source-a']}{event.event}",
                type: SurveyQuestionType.Open,
            },
        ])

        const copied = remapSurveyResponseProperties(message, {
            id: 'target-survey',
            name: 'Target survey',
            type: SurveyType.Popover,
            enable_partial_responses: true,
            questions: [],
        })

        expect(copied).toContain('\\{event.event}')
        expect(copied).not.toContain('\\\\{event.event}')
    })

    it('keeps a label brace escaped when a copied input carries the compiled label', () => {
        const question = '$survey_response_x $survey_response_x{event.event} $survey_response_target-a\\'
        const value = getDefaultSurveyMessage([{ id: 'source-a', question, type: SurveyQuestionType.Open }])

        const copied = remapSurveyResponseProperties(
            { text: { value, bytecode: ['_H', 1, 32, `- ${question}: `] } },
            {
                id: 'target-survey',
                name: 'Target survey',
                type: SurveyType.Popover,
                enable_partial_responses: true,
                questions: [{ id: 'target-a', question: 'First?', type: SurveyQuestionType.Open }],
            }
        )

        expect(copied.text.value).not.toMatch(/(?<!\\)\{event\.event\}/)
    })

    it('leaves a copied response unmapped when its target question cannot have a token', () => {
        const copied = remapSurveyResponseProperties("First: {event.properties['$survey_response_source-a']}", {
            id: 'target-survey',
            name: 'Target survey',
            type: SurveyType.Popover,
            enable_partial_responses: true,
            questions: [
                { id: "it's", question: 'First?', type: SurveyQuestionType.Open },
                { id: 'target-b', question: 'Second?', type: SurveyQuestionType.Open },
            ],
        })

        expect(copied).toEqual('First: ')
    })

    it.each([
        ['one source id starts with another', ['q1', 'q10'], ['x', 'y']],
        ['the target ids are the source ids in another order', ['a', 'b'], ['b', 'a']],
    ])('binds each copied response to the target question in the same position when %s', (_, sourceIds, targetIds) => {
        const messageFor = (ids: string[]): string =>
            ids.map((id, index) => `${index}: {event.properties['$survey_response_${id}']}`).join(' ')

        expect(
            remapSurveyResponseProperties(messageFor(sourceIds), {
                id: 'target-survey',
                name: 'Target survey',
                type: SurveyType.Popover,
                enable_partial_responses: true,
                questions: targetIds.map((id) => ({ id, question: 'Question?', type: SurveyQuestionType.Open })),
            })
        ).toEqual(messageFor(targetIds))
    })

    it.each([
        ['dotted access', 'Answer: {event.properties.$survey_response_q1}'],
        ['plain text', 'Reads $survey_response_q1 today'],
        ['a key no question id can produce', "Answer: {event.properties['$survey_response_q1|x']}"],
    ])('leaves a copied response key written as %s unchanged', (_, message) => {
        expect(
            remapSurveyResponseProperties(message, {
                id: 'target-survey',
                name: 'Target survey',
                type: SurveyType.Popover,
                enable_partial_responses: true,
                questions: [{ id: 'target-a', question: 'First?', type: SurveyQuestionType.Open }],
            })
        ).toEqual(message)
    })

    it('remaps copied survey response properties to the target survey questions by order', () => {
        const copiedInputs = {
            text: {
                value: "First: {event.properties['$survey_response_source-a']} second: {event.properties['$survey_response_source-b']}",
            },
            body: {
                value: {
                    '$survey_response_source-a': "{event.properties['$survey_response_source-a']}",
                    nested: ["{event.properties['$survey_response_source-b']}"],
                },
            },
        }

        expect(
            remapSurveyResponseProperties(copiedInputs, {
                id: 'target-survey',
                name: 'Target survey',
                type: SurveyType.Popover,
                enable_partial_responses: true,
                questions: [
                    { id: 'target-a', question: 'First?', type: SurveyQuestionType.Open },
                    { id: 'target-b', question: 'Second?', type: SurveyQuestionType.Open },
                ],
            })
        ).toEqual({
            text: {
                value: "First: {event.properties['$survey_response_target-a']} second: {event.properties['$survey_response_target-b']}",
            },
            body: {
                value: {
                    '$survey_response_target-a': "{event.properties['$survey_response_target-a']}",
                    nested: ["{event.properties['$survey_response_target-b']}"],
                },
            },
        })
    })

    it.each([NEW_SURVEY.id, ''])('returns no query when building a last-response lookup for survey id "%s"', (id) => {
        expect(buildLastSurveyResponseQuery(id, null)).toBeNull()
    })

    it('builds a last-response events query scoped to the survey when the notification has no filters', () => {
        const query = buildLastSurveyResponseQuery('survey-abc', null)
        expect(query).toMatchObject({
            kind: NodeKind.EventsQuery,
            select: ['*', 'person'],
            limit: 1,
            after: '-90d',
            orderBy: ['timestamp DESC'],
            events: [SurveyEventName.SENT, SurveyEventName.DISMISSED],
        })
        expect(query?.fixedProperties).toEqual([
            {
                key: SurveyEventProperties.SURVEY_ID,
                type: PropertyFilterType.Event,
                value: 'survey-abc',
                operator: PropertyOperator.Exact,
            },
        ])
    })

    it('requires the last response to match one of the notification event filters', () => {
        const completedFilter: EventPropertyFilter = {
            key: SurveyEventProperties.SURVEY_COMPLETED,
            type: PropertyFilterType.Event,
            value: true,
            operator: PropertyOperator.Exact,
        }
        const ratingFilter: EventPropertyFilter = {
            key: '$survey_response_question-1',
            type: PropertyFilterType.Event,
            value: 8,
            operator: PropertyOperator.GreaterThanOrEqual,
        }
        const globalFilter: EventPropertyFilter = {
            key: '$browser',
            type: PropertyFilterType.Event,
            value: 'Chrome',
            operator: PropertyOperator.Exact,
        }

        const query = buildLastSurveyResponseQuery('survey-abc', {
            events: [
                { id: SurveyEventName.SENT, type: 'events', properties: [completedFilter, ratingFilter] },
                { id: SurveyEventName.DISMISSED, type: 'events', properties: [] },
            ],
            properties: [globalFilter],
            filter_test_accounts: true,
        })

        expect(query?.event).toBeUndefined()
        expect(query?.events).toBeUndefined()
        expect(query?.filterTestAccounts).toBe(true)
        expect(query?.fixedProperties).toEqual([
            {
                key: SurveyEventProperties.SURVEY_ID,
                type: PropertyFilterType.Event,
                value: 'survey-abc',
                operator: PropertyOperator.Exact,
            },
            {
                type: FilterLogicalOperator.And,
                values: [
                    {
                        type: FilterLogicalOperator.Or,
                        values: [
                            {
                                type: FilterLogicalOperator.And,
                                values: [
                                    completedFilter,
                                    ratingFilter,
                                    { type: PropertyFilterType.HogQL, key: "event = 'survey sent'" },
                                ],
                            },
                            {
                                type: FilterLogicalOperator.And,
                                values: [{ type: PropertyFilterType.HogQL, key: "event = 'survey dismissed'" }],
                            },
                        ],
                    },
                    { type: FilterLogicalOperator.And, values: [globalFilter] },
                ],
            },
        ])
    })

    it.each([
        [
            'copies an exact value the sample is missing',
            { key: '$browser', operator: PropertyOperator.Exact, value: 'Chrome' },
            'Chrome',
        ],
        [
            'copies the first accepted value of an is-any-of filter',
            { key: '$survey_response_q1', operator: PropertyOperator.Exact, value: ['Other', 'Bug'] },
            'Other',
        ],
        [
            'leaves the sample alone for a negated filter',
            { key: '$survey_response_q1', operator: PropertyOperator.IsNot, value: 'Other' },
            // The example globals answer an open question with its own text.
            'What could be better?',
        ],
    ])('aligning sample globals with the notification filter %s', (_name, property, expected) => {
        const globals = buildSurveyExampleInvocationGlobals({
            survey: {
                id: 'survey-abc',
                name: 'Survey',
                questions: [{ id: 'q1', question: 'What could be better?', type: SurveyQuestionType.Open }],
            },
            projectId: 1,
            projectName: 'Project',
            projectUrl: 'https://example.com/project/1',
        })

        const aligned = alignGlobalsWithNotificationFilter(globals, {
            events: [
                {
                    id: SurveyEventName.SENT,
                    type: 'events',
                    properties: [{ ...property, type: PropertyFilterType.Event } as EventPropertyFilter],
                },
            ],
        })

        expect(aligned.event.properties[property.key]).toEqual(expected)
    })

    it('removes copied survey response properties that do not have a target question', () => {
        const copiedInputs = {
            text: {
                value: "First: {event.properties['$survey_response_source-a']} extra: {event.properties['$survey_response_source-b']}",
            },
            body: {
                value: {
                    '$survey_response_source-a': "{event.properties['$survey_response_source-a']}",
                    '$survey_response_source-b': "{event.properties['$survey_response_source-b']}",
                },
            },
        }

        expect(
            remapSurveyResponseProperties(copiedInputs, {
                id: 'target-survey',
                name: 'Target survey',
                type: SurveyType.Popover,
                enable_partial_responses: true,
                questions: [{ id: 'target-a', question: 'First?', type: SurveyQuestionType.Open }],
            })
        ).toEqual({
            text: {
                value: "First: {event.properties['$survey_response_target-a']} extra: ",
            },
            body: {
                value: {
                    '$survey_response_target-a': "{event.properties['$survey_response_target-a']}",
                },
            },
        })
    })

    // The full Hog editor can put a restriction on either sent branch, so both indexes have to
    // survive the rebuild. Properties are AND'd, so losing one would widen delivery.
    it.each([0, 1])('keeps a restriction added outside the modal on sent branch %s', (branchIndex) => {
        const customRestriction: EventPropertyFilter = {
            key: '$browser',
            type: PropertyFilterType.Event,
            value: 'Chrome',
            operator: PropertyOperator.Exact,
        }
        const saved = getSurveyNotificationFilters('survey-abc', false)
        const branch = saved.events![branchIndex]
        branch.properties = [...(branch.properties ?? []), customRestriction]

        const merged = mergeResponseFiltersIntoExistingFilters(
            saved,
            getSurveyNotificationFilters('survey-abc', false),
            []
        )

        const sentBranches = merged?.events?.filter((event) => event.id === SurveyEventName.SENT)
        expect(sentBranches).toHaveLength(2)
        for (const sentBranch of sentBranches ?? []) {
            expect(sentBranch.properties).toContainEqual(customRestriction)
        }
    })

    it('does not accumulate copies of a custom restriction across repeated saves', () => {
        const customRestriction: EventPropertyFilter = {
            key: '$browser',
            type: PropertyFilterType.Event,
            value: 'Chrome',
            operator: PropertyOperator.Exact,
        }
        const saved = getSurveyNotificationFilters('survey-abc', false)
        saved.events![0].properties = [...(saved.events![0].properties ?? []), customRestriction]

        // Reloading between saves is what makes this bite: the restriction lands on both branches,
        // and coming back from the API they are equal but distinct objects, so a merge that
        // deduplicated by object identity would keep both copies and double them on every save.
        const reload = (filters: HogFunctionType['filters']): HogFunctionType['filters'] =>
            JSON.parse(JSON.stringify(filters))
        let merged = mergeResponseFiltersIntoExistingFilters(
            saved,
            getSurveyNotificationFilters('survey-abc', false),
            []
        )
        merged = mergeResponseFiltersIntoExistingFilters(
            reload(merged),
            getSurveyNotificationFilters('survey-abc', false),
            []
        )

        const sentBranches = merged?.events?.filter((event) => event.id === SurveyEventName.SENT)
        for (const sentBranch of sentBranches ?? []) {
            const copies = (sentBranch.properties ?? []).filter(
                (property) => 'key' in property && property.key === customRestriction.key
            )
            expect(copies).toHaveLength(1)
        }
    })

    // Removing the sent branches through the full editor is how a notification is made
    // dismissal-only. Rebuilding them unconditionally would hand it back the completed-response
    // branches on the next unrelated save, sending exactly what the user opted out of.
    it('leaves a dismissal-only notification without sent branches', () => {
        const saved = getSurveyNotificationFilters('survey-abc', false)
        saved.events = saved.events?.filter((event) => event.id === SurveyEventName.DISMISSED)

        const merged = mergeResponseFiltersIntoExistingFilters(
            saved,
            getSurveyNotificationFilters('survey-abc', false),
            []
        )

        expect(merged?.events?.filter((event) => event.id === SurveyEventName.SENT)).toHaveLength(0)
        expect(merged?.events?.filter((event) => event.id === SurveyEventName.DISMISSED)).toHaveLength(1)
    })

    it('builds the sample test globals for the current project', () => {
        const globals = buildTemplateGlobals({ ...NEW_SURVEY, id: 'survey-abc' }, { id: 42, name: 'Acme' } as TeamType)

        expect(globals.project).toEqual({ id: 42, name: 'Acme', url: `${window.location.origin}/project/42` })
        expect(globals.event.properties.$survey_id).toEqual('survey-abc')
    })
})
