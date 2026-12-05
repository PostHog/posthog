import { MOCK_TEAM_ID } from 'lib/api.mock'

import { expectLogic } from 'kea-test-utils'
import posthog from 'posthog-js'
import type { MouseEvent } from 'react'

import { LemonDialog } from '@posthog/lemon-ui'

import { useMocks } from '~/mocks/jest'
import type { MockResolverInfo } from '~/mocks/utils'
import { initKeaTests } from '~/test/init'
import { EventPropertyFilter, FilterLogicalOperator, PropertyFilterType, PropertyOperator } from '~/types'

import { issueTagDefinitionsLogic } from '../../../components/IssueFilters/issueTagDefinitionsLogic'
import { issueQueryOptionsLogic } from '../../../components/IssueQueryOptions/issueQueryOptionsLogic'
import { DecisionModelRuleAvailabilityEnumApi, IssueTagRuleKindEnumApi } from '../../../generated/api.schemas'
import { rulesLogic } from '../rules/rulesLogic'
import { ErrorTrackingRuleType, ErrorTrackingTagRule } from '../rules/types'
import { tagRuleModalLogic } from './tagRuleModalLogic'

const TAG_RULES_PATH = `/api/projects/${MOCK_TEAM_ID}/error_tracking/tag_rules/`

const browserFilter: EventPropertyFilter = {
    key: '$browser',
    value: ['Firefox'],
    operator: PropertyOperator.Exact,
    type: PropertyFilterType.Event,
}

const persistedRule: ErrorTrackingTagRule = {
    id: 'rule-id',
    key: 'rule_0123',
    label: 'Firefox',
    description: 'Errors from Firefox.',
    color: 'teal',
    kind: IssueTagRuleKindEnumApi.Property,
    question: '',
    filters: { type: FilterLogicalOperator.And, values: [browserFilter] },
    order_key: 0,
    disabled_data: { message: 'The rule failed.' },
    created_at: '2026-11-16T00:00:00Z',
    updated_at: '2026-11-16T00:00:00Z',
}

const questionRule: ErrorTrackingTagRule = {
    ...persistedRule,
    id: 'question-rule-id',
    key: 'rule_4567',
    label: 'Network',
    kind: IssueTagRuleKindEnumApi.DecisionModel,
    question: 'Did a network request fail?',
    filters: { type: FilterLogicalOperator.And, values: [] },
    disabled_data: null,
}

type TagRuleModalLogic = ReturnType<typeof tagRuleModalLogic.build>

describe('tagRuleModalLogic', () => {
    let rules: ErrorTrackingTagRule[]
    let decisionModelRules: DecisionModelRuleAvailabilityEnumApi
    let requests: { method: string; path: string; body: unknown }[]

    beforeEach(() => {
        rules = [persistedRule]
        decisionModelRules = DecisionModelRuleAvailabilityEnumApi.Available
        requests = []
        const record = async ({ request }: MockResolverInfo): Promise<void> => {
            requests.push({ method: request.method, path: new URL(request.url).pathname, body: await request.json() })
        }
        useMocks({
            get: {
                '/api/projects/:team_id/error_tracking/tag_rules/': () => ({
                    results: rules,
                    decision_model_rule_availability: decisionModelRules,
                }),
                '/api/projects/:team_id/error_tracking/issues/tag_definitions/': () => ({
                    results: rules
                        .filter((rule) => !rule.disabled_data)
                        .map(({ key, label, description, color }) => ({ key, label, description, color })),
                }),
            },
            post: {
                '/api/projects/:team_id/error_tracking/tag_rules/': async (info) => {
                    await record(info)
                    return [201, persistedRule]
                },
            },
            put: {
                '/api/projects/:team_id/error_tracking/tag_rules/:id/': async (info) => {
                    await record(info)
                    return [204]
                },
            },
            delete: {
                '/api/projects/:team_id/error_tracking/tag_rules/:id/': ({ params }) => {
                    rules = rules.filter((rule) => rule.id !== params.id)
                    return [204]
                },
            },
        })
        initKeaTests()
    })

    // An edit sends the filters even when only the label changed, because saving the filters re-enables a disabled
    // rule, as the modal's disabled banner says. The API rejects filters on a decision model rule, so an edit of one
    // sends its question in their place.
    it.each<{
        name: string
        rule?: ErrorTrackingTagRule
        edit: (logic: TagRuleModalLogic) => void
        request: { method: string; path: string; body: Record<string, unknown> }
        opened: Record<string, unknown>
    }>([
        {
            name: 'creates a new property rule after the existing ones',
            edit: (logic) => {
                logic.actions.updateRule({
                    ...logic.values.rule,
                    filters: { type: FilterLogicalOperator.And, values: [browserFilter] },
                })
                logic.actions.updateColor('orange')
                logic.actions.updateLabel('Firefox users')
            },
            request: {
                method: 'POST',
                path: TAG_RULES_PATH,
                body: {
                    label: 'Firefox users',
                    description: '',
                    color: 'orange',
                    kind: 'property',
                    filters: { type: FilterLogicalOperator.And, values: [browserFilter] },
                    order_key: persistedRule.order_key + 1,
                },
            },
            opened: { mode: 'create' },
        },
        {
            name: 'saves an edit of a property rule with its filters',
            rule: persistedRule,
            edit: (logic) => logic.actions.updateLabel('Firefox users'),
            request: {
                method: 'PUT',
                path: `${TAG_RULES_PATH}${persistedRule.id}/`,
                body: {
                    label: 'Firefox users',
                    description: persistedRule.description,
                    color: persistedRule.color,
                    filters: persistedRule.filters,
                },
            },
            opened: { mode: 'edit', kind: 'property' },
        },
        {
            name: 'creates a new decision model rule without the filters added before the kind changed',
            edit: (logic) => {
                logic.actions.updateRule({
                    ...logic.values.rule,
                    filters: { type: FilterLogicalOperator.And, values: [browserFilter] },
                })
                logic.actions.updateKind(IssueTagRuleKindEnumApi.DecisionModel)
                logic.actions.updateQuestion(' Did a network request fail? ')
                logic.actions.updateLabel('Network')
            },
            request: {
                method: 'POST',
                path: TAG_RULES_PATH,
                body: {
                    label: 'Network',
                    description: '',
                    color: null,
                    kind: 'decision_model',
                    question: 'Did a network request fail?',
                    order_key: persistedRule.order_key + 1,
                },
            },
            opened: { mode: 'create' },
        },
        {
            name: 'saves a new label of a decision model rule with its question and no filters',
            rule: questionRule,
            edit: (logic) => logic.actions.updateLabel('Network errors'),
            request: {
                method: 'PUT',
                path: `${TAG_RULES_PATH}${questionRule.id}/`,
                body: {
                    label: 'Network errors',
                    description: questionRule.description,
                    color: questionRule.color,
                    question: questionRule.question,
                },
            },
            opened: { mode: 'edit', kind: 'decision_model' },
        },
        {
            name: 'saves a new question of a decision model rule',
            rule: questionRule,
            edit: (logic) => logic.actions.updateQuestion('Did a database query time out?'),
            request: {
                method: 'PUT',
                path: `${TAG_RULES_PATH}${questionRule.id}/`,
                body: {
                    label: questionRule.label,
                    description: questionRule.description,
                    color: questionRule.color,
                    question: 'Did a database query time out?',
                },
            },
            opened: { mode: 'edit', kind: 'decision_model' },
        },
    ])('$name and reloads the list', async ({ rule, edit, request, opened }) => {
        const capture = jest.spyOn(posthog, 'capture')
        const logic = tagRuleModalLogic()
        logic.mount()
        const list = rulesLogic({ ruleType: ErrorTrackingRuleType.Tag })
        await expectLogic(list, () => list.actions.loadRules()).toFinishAllListeners()

        logic.actions.openModal(rule)
        edit(logic)
        await expectLogic(logic, () => logic.actions.saveRule()).toFinishAllListeners()

        expect(requests).toEqual([request])
        expect(logic.values.isOpen).toBe(false)
        expect(list.values.rules).toEqual([persistedRule])
        expect(capture).toHaveBeenCalledWith('error_tracking_tag_rule_modal_opened', {
            ...opened,
            decision_model_rule_availability: 'available',
        })
        capture.mockRestore()
    })

    // The browser cannot read the server-only flag that gates decision model rules, so the list response is the gate.
    // A project that the API does not say can have them must see the modal without a rule kind, and the section
    // without the text about them. A project that holds such a rule and lost access still sees both for that rule.
    it.each<{
        name: string
        availability: DecisionModelRuleAvailabilityEnumApi | null
        rule?: ErrorTrackingTagRule
        expected: { showsRuleKind: boolean; canUseDecisionModel: boolean; mentionsDecisionModelRules: boolean }
    }>([
        {
            name: 'offers the kind to a project that can create decision model rules',
            availability: 'available',
            expected: { showsRuleKind: true, canUseDecisionModel: true, mentionsDecisionModelRules: true },
        },
        {
            name: 'shows the kind and blocks the decision model without AI approval',
            availability: 'ai_data_processing_not_approved',
            expected: { showsRuleKind: true, canUseDecisionModel: false, mentionsDecisionModelRules: true },
        },
        {
            name: 'hides the kind from a project that cannot have decision model rules',
            availability: 'unavailable',
            expected: { showsRuleKind: false, canUseDecisionModel: false, mentionsDecisionModelRules: false },
        },
        {
            name: 'hides the kind until the list says what the project can have',
            availability: null,
            expected: { showsRuleKind: false, canUseDecisionModel: false, mentionsDecisionModelRules: false },
        },
        {
            name: 'shows the kind of a decision model rule that a project without access holds',
            availability: 'unavailable',
            rule: questionRule,
            expected: { showsRuleKind: true, canUseDecisionModel: false, mentionsDecisionModelRules: true },
        },
    ])('$name', async ({ availability, rule, expected }) => {
        if (rule) {
            rules = [rule]
        }
        const logic = tagRuleModalLogic()
        logic.mount()
        if (availability) {
            decisionModelRules = availability
            const list = rulesLogic({ ruleType: ErrorTrackingRuleType.Tag })
            await expectLogic(list, () => list.actions.loadRules()).toFinishAllListeners()
        }

        logic.actions.openModal(rule)

        expect(logic.values).toMatchObject(expected)
    })

    // An edit that changes which properties the filters read makes the backend delete every tag the rule applied.
    it.each([
        ['saves an edit to a filter value at once', { ...browserFilter, value: ['Chrome'] }, 0],
        ['asks before an edit to a filter property removes the existing tags', { ...browserFilter, key: '$os' }, 1],
    ])('%s', async (_, filter, dialogs) => {
        let pressSave = (): void => {}
        const dialog = jest.spyOn(LemonDialog, 'open').mockImplementation(({ primaryButton }) => {
            pressSave = () => primaryButton?.onClick?.({} as MouseEvent<HTMLButtonElement>)
        })
        const logic = tagRuleModalLogic()
        logic.mount()
        const filters = { type: FilterLogicalOperator.And, values: [filter] }

        logic.actions.openModal(persistedRule)
        logic.actions.updateRule({ ...persistedRule, filters })
        await expectLogic(logic, () => logic.actions.saveRule()).toFinishAllListeners()

        expect(requests).toHaveLength(1 - dialogs)
        pressSave()
        await expectLogic(logic).toFinishAllListeners()
        expect(requests).toEqual([
            {
                method: 'PUT',
                path: `${TAG_RULES_PATH}${persistedRule.id}/`,
                body: {
                    label: persistedRule.label,
                    description: persistedRule.description,
                    color: persistedRule.color,
                    filters,
                },
            },
        ])
        dialog.mockRestore()
    })

    // A rule reads only the first exception of a new issue. A preview that counts every matching exception counts
    // issues that the rule never labels.
    it('previews the first exception of each issue first seen in the selected window', async () => {
        let sentQuery: unknown = null
        const recordQuery = async ({ request }: MockResolverInfo): Promise<Record<string, unknown>> => {
            sentQuery = ((await request.json()) as { query: unknown }).query
            return { results: [[2, 2]] }
        }
        useMocks({
            post: {
                '/api/projects/:team_id/query/:kind/': recordQuery,
                '/api/environments/:team_id/query/:kind/': recordQuery,
            },
        })
        const logic = tagRuleModalLogic()
        logic.mount()

        logic.actions.openModal(persistedRule)
        await expectLogic(logic, () => logic.actions.increaseDateRange()).toFinishAllListeners()

        expect(sentQuery).toMatchObject({
            after: '-30d',
            where: [
                expect.stringMatching(
                    /argMin\(uuid, timestamp\).*HAVING min\(first_seen\) >= now\(\) - INTERVAL 30 DAY/
                ),
            ],
        })
        expect(logic.values.matchResult).toEqual({ exceptionCount: 2, issueCount: 2 })
    })

    // The issue list loads its label definitions once, and the query ignores a label that no longer exists. A filter on
    // a deleted rule's label would then claim to narrow a list it does not narrow.
    it.each(['the rule modal', 'the list'])(
        'clears an open issue list filter on a rule deleted from %s',
        async (deletedFrom) => {
            const enabledRule = { ...persistedRule, disabled_data: null }
            rules = [enabledRule]
            const options = issueQueryOptionsLogic({ logicKey: 'test' })
            options.mount()
            await expectLogic(issueTagDefinitionsLogic, () => {
                issueTagDefinitionsLogic.mount()
            }).toFinishAllListeners()
            options.actions.setIssueTagState(enabledRule.key, 'has')

            const logic = tagRuleModalLogic()
            logic.mount()
            const list = rulesLogic({ ruleType: ErrorTrackingRuleType.Tag })
            await expectLogic(list, () => list.actions.loadRules()).toFinishAllListeners()
            expect(options.values.issueTags).toEqual({ has: [enabledRule.key], hasNot: [] })

            if (deletedFrom === 'the rule modal') {
                logic.actions.openModal(enabledRule)
                await expectLogic(logic, () => logic.actions.deleteRule()).toFinishAllListeners()
            } else {
                list.actions.startSelectingRules()
                list.actions.toggleSelectedRule(enabledRule.id)
                await expectLogic(list, () => list.actions.deleteSelectedRules()).toFinishAllListeners()
            }

            expect(options.values.issueTags).toBeNull()
        }
    )

    // A bulk delete that rejects as a whole keeps the deleted rules in the list, so a retry hits their 404s, and the
    // issue list keeps a filter on a label that is gone.
    it('removes the deleted rules and keeps the failed one when part of a bulk delete fails', async () => {
        const deletedRule = { ...persistedRule, disabled_data: null }
        const failingRule = { ...deletedRule, id: 'failing-rule-id', key: 'rule_4567', label: 'Safari' }
        rules = [deletedRule, failingRule]
        useMocks({
            delete: {
                '/api/projects/:team_id/error_tracking/tag_rules/:id/': ({ params }) => {
                    if (params.id === failingRule.id) {
                        return [500]
                    }
                    rules = rules.filter((rule) => rule.id !== params.id)
                    return [204]
                },
            },
        })
        const options = issueQueryOptionsLogic({ logicKey: 'test' })
        options.mount()
        await expectLogic(issueTagDefinitionsLogic, () => {
            issueTagDefinitionsLogic.mount()
        }).toFinishAllListeners()
        options.actions.setIssueTagState(deletedRule.key, 'has')
        tagRuleModalLogic.mount()
        const list = rulesLogic({ ruleType: ErrorTrackingRuleType.Tag })
        await expectLogic(list, () => list.actions.loadRules()).toFinishAllListeners()

        list.actions.startSelectingRules()
        list.actions.setSelectedRuleIds([deletedRule.id, failingRule.id])
        await expectLogic(list, () => list.actions.deleteSelectedRules()).toFinishAllListeners()

        expect(list.values.rules.map((rule) => rule.id)).toEqual([failingRule.id])
        expect(options.values.issueTags).toBeNull()
    })

    // Cancel clears the selection while the deletes run. Reading the selection after them treats every delete as failed.
    it('removes deleted rules when the selection is cancelled while the deletes run', async () => {
        const deletedRule = { ...persistedRule, disabled_data: null }
        rules = [deletedRule]
        let releaseDelete: () => void = () => {}
        const deleteGate = new Promise<void>((resolve) => {
            releaseDelete = resolve
        })
        useMocks({
            delete: {
                '/api/projects/:team_id/error_tracking/tag_rules/:id/': async ({ params }) => {
                    await deleteGate
                    rules = rules.filter((rule) => rule.id !== params.id)
                    return [204]
                },
            },
        })
        tagRuleModalLogic.mount()
        const list = rulesLogic({ ruleType: ErrorTrackingRuleType.Tag })
        await expectLogic(list, () => list.actions.loadRules()).toFinishAllListeners()

        list.actions.startSelectingRules()
        list.actions.setSelectedRuleIds([deletedRule.id])
        list.actions.deleteSelectedRules()
        list.actions.cancelSelectingRules()
        releaseDelete()
        await expectLogic(list).toFinishAllListeners()

        expect(list.values.rules).toEqual([])
    })
})
