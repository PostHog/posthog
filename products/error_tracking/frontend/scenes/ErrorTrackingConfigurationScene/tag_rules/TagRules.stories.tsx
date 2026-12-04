import type { Meta, StoryObj } from '@storybook/react'
import { within } from '@testing-library/dom'
import { useActions } from 'kea'
import { useEffect } from 'react'

import { FEATURE_FLAGS } from 'lib/constants'

import { mswDecorator } from '~/mocks/browser'
import { FilterLogicalOperator, PropertyFilterType, PropertyOperator } from '~/types'

import { expect } from 'storybook/test'

import { DecisionModelRuleAvailabilityEnumApi, IssueTagRuleKindEnumApi } from '../../../generated/api.schemas'
import type { ErrorTrackingTagRule } from '../rules/types'
import { tagRuleModalLogic } from './tagRuleModalLogic'
import { TagRules } from './TagRules'

const RULES: ErrorTrackingTagRule[] = [
    {
        id: '0193a3f0-0000-7000-8000-000000000001',
        key: 'rule_0193a3f000007000800000000001',
        label: 'Checkout',
        description: 'Errors raised on the checkout pages.',
        color: 'teal',
        kind: IssueTagRuleKindEnumApi.Property,
        question: '',
        filters: {
            type: FilterLogicalOperator.And,
            values: [
                {
                    key: '$current_url',
                    value: '/checkout',
                    operator: PropertyOperator.IContains,
                    type: PropertyFilterType.Event,
                },
            ],
        },
        order_key: 0,
        disabled_data: null,
        created_at: '2026-11-02T10:00:00Z',
        updated_at: '2026-11-02T10:00:00Z',
    },
    {
        id: '0193a3f0-0000-7000-8000-000000000002',
        key: 'rule_0193a3f000007000800000000002',
        label: 'Unhandled errors in old Safari and Firefox versions that customers still report',
        description: '',
        color: null,
        kind: IssueTagRuleKindEnumApi.Property,
        question: '',
        filters: {
            type: FilterLogicalOperator.Or,
            values: [
                {
                    key: '$browser',
                    value: ['Safari', 'Firefox'],
                    operator: PropertyOperator.Exact,
                    type: PropertyFilterType.Event,
                },
                {
                    key: '$exception_handled',
                    value: ['false'],
                    operator: PropertyOperator.Exact,
                    type: PropertyFilterType.Event,
                },
            ],
        },
        order_key: 1,
        disabled_data: null,
        created_at: '2026-11-03T10:00:00Z',
        updated_at: '2026-11-09T10:00:00Z',
    },
    {
        id: '0193a3f0-0000-7000-8000-000000000003',
        key: 'rule_0193a3f000007000800000000003',
        label: 'Large orders',
        description: 'Errors on orders above 1,000.',
        color: 'orange',
        kind: IssueTagRuleKindEnumApi.Property,
        question: '',
        filters: {
            type: FilterLogicalOperator.And,
            values: [
                {
                    key: 'order_total',
                    value: 1000,
                    operator: PropertyOperator.GreaterThan,
                    type: PropertyFilterType.Event,
                },
            ],
        },
        order_key: 2,
        disabled_data: { message: 'The rule exceeds the maximum bytecode size.' },
        created_at: '2026-11-04T10:00:00Z',
        updated_at: '2026-11-04T10:00:00Z',
    },
    {
        id: '0193a3f0-0000-7000-8000-000000000004',
        key: 'rule_0193a3f000007000800000000004',
        label: 'Network failure',
        description: '',
        color: 'purple',
        kind: IssueTagRuleKindEnumApi.DecisionModel,
        question: 'Did this error happen because a network request failed or timed out?',
        filters: { type: FilterLogicalOperator.And, values: [] },
        order_key: 3,
        disabled_data: null,
        created_at: '2026-11-05T10:00:00Z',
        updated_at: '2026-11-05T10:00:00Z',
    },
]

// The API decides whether a project can create decision model rules, so each story sets it in the list response.
function tagRulesList(decision_model_rules: DecisionModelRuleAvailabilityEnumApi): ReturnType<typeof mswDecorator> {
    return mswDecorator({
        get: { '/api/projects/:team_id/error_tracking/tag_rules/': { results: RULES, decision_model_rules } },
    })
}

const meta: Meta<typeof TagRules> = {
    title: 'Scenes-App/ErrorTracking/Settings/TagRules',
    component: TagRules,
    decorators: [tagRulesList(DecisionModelRuleAvailabilityEnumApi.Available)],
    // A narrow container matches a settings scene with the side panel open.
    render: () => (
        <div className="w-[520px]">
            <TagRules />
        </div>
    ),
    parameters: {
        layout: 'padded',
        mockDate: '2026-11-16',
        testOptions: { snapshotBrowsers: [], waitForSelector: 'text=Large orders' },
    },
}
export default meta

type Story = StoryObj<typeof TagRules>

// The meta takes no snapshot, so a play function is the only check a story here makes.
export const List: Story = {
    play: async ({ canvasElement }) => {
        await expect(await within(canvasElement).findByText(RULES[3].question)).toBeVisible()
    },
}

export const ListQuill: Story = {
    ...List,
    parameters: { featureFlags: [FEATURE_FLAGS.TODAY_RAIL_NAV] },
}

function TagRulesWithModalOpen({
    rule,
    kind,
}: {
    rule?: ErrorTrackingTagRule
    kind?: IssueTagRuleKindEnumApi
}): JSX.Element {
    const { openModal, updateKind } = useActions(tagRuleModalLogic)
    useEffect(() => {
        openModal(rule)
        if (kind) {
            updateKind(kind)
        }
    }, [openModal, updateKind, rule, kind])
    return <TagRules />
}

export const EditDisabledRule: Story = {
    render: () => (
        <div className="w-[520px]">
            <TagRulesWithModalOpen rule={RULES[2]} />
        </div>
    ),
    parameters: { testOptions: { waitForSelector: 'text=The rule exceeds the maximum bytecode size.' } },
}

export const NewPropertyRule: Story = {
    render: () => (
        <div className="w-[520px]">
            <TagRulesWithModalOpen />
        </div>
    ),
    parameters: { testOptions: { waitForSelector: 'text=Decision model says yes' } },
}

export const NewDecisionModelRule: Story = {
    render: () => (
        <div className="w-[520px]">
            <TagRulesWithModalOpen kind={IssueTagRuleKindEnumApi.DecisionModel} />
        </div>
    ),
    parameters: { testOptions: { waitForSelector: 'text=Yes/no question' } },
}

export const NewRuleWithoutAIApproval: Story = {
    decorators: [tagRulesList(DecisionModelRuleAvailabilityEnumApi.AiDataProcessingNotApproved)],
    render: () => (
        <div className="w-[520px]">
            <TagRulesWithModalOpen />
        </div>
    ),
    parameters: { testOptions: { waitForSelector: 'text=An admin can approve it in' } },
}

// A project that cannot have decision model rules sees no rule kind in the modal, only the filters.
export const NewRuleWithDecisionModelUnavailable: Story = {
    decorators: [tagRulesList(DecisionModelRuleAvailabilityEnumApi.Unavailable)],
    render: () => (
        <div className="w-[520px]">
            <TagRulesWithModalOpen />
        </div>
    ),
    play: async ({ canvasElement }) => {
        const body = within(canvasElement.ownerDocument.body)
        // The rule kind is also hidden until the list loads, so the check waits for a rule from the list.
        await body.findByText('Large orders')
        const dialog = await body.findByRole('dialog')
        await expect(dialog.querySelector('[data-attr^="error-tracking-tag-rule-kind-"]')).toBeNull()
    },
}

// A project that lost the decision model can still change the tag of a decision model rule it holds.
export const EditDecisionModelRuleUnavailable: Story = {
    decorators: [tagRulesList(DecisionModelRuleAvailabilityEnumApi.Unavailable)],
    render: () => (
        <div className="w-[520px]">
            <TagRulesWithModalOpen rule={RULES[3]} />
        </div>
    ),
    play: async ({ canvasElement }) => {
        const dialog = within(await within(canvasElement.ownerDocument.body).findByRole('dialog'))
        await dialog.findByText(/This rule tags no new issues/)
        await expect(dialog.getByRole('button', { name: 'Save' })).toHaveAttribute('aria-disabled', 'false')
        await expect(dialog.queryByText('Test rule')).toBeNull()
    },
}
