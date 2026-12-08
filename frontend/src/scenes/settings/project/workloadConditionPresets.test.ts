import type { WorkloadProviderApi } from '~/generated/core/api.schemas'

import {
    conditionLabel,
    CUSTOM_CONDITION,
    conditionsError,
    conditionsFromRows,
    defaultConditionRows,
    rowsFromConditions,
    type WorkloadConditionRow,
} from './workloadConditionPresets'

const claim = (name: string, label: string): WorkloadProviderApi['condition_claims'][number] => ({
    name,
    label,
    help_text: '',
    placeholder: '',
})

const PROVIDER = {
    key: 'github_actions',
    name: 'GitHub Actions',
    issuer: 'https://token.actions.githubusercontent.com',
    docs_url: 'https://posthog.com/docs',
    subject_claim: claim('repository_id', 'Repository ID'),
    subject_name_claim: claim('repository', 'Repository'),
    condition_claims: [
        claim('ref', 'Branch or tag'),
        claim('event_name', 'Event'),
        claim('environment', 'Environment'),
    ],
    condition_presets: [
        {
            key: 'branch_push',
            label: 'Pushes to a branch',
            help_text: '',
            conditions: { ref: 'refs/heads/{value}', event_name: 'push' },
            takes_value: true,
            placeholder: 'main',
            default_value: 'main',
        },
        {
            key: 'environment',
            label: 'A deployment environment',
            help_text: '',
            conditions: { environment: '{value}' },
            takes_value: true,
            placeholder: 'production',
            default_value: 'production',
        },
    ],
    condition_companions: [],
    can_resolve_subject: true,
    required_condition_claims: [],
    account_condition_claims: [],
    required_presets: [],
    default_presets: ['branch_push'],
    subject_lookup_conditions: {},
    setup_snippet: 'HOG_HOST: {host}',
    free_condition_claims: false,
    max_token_lifetime_seconds: null,
} as WorkloadProviderApi

describe('workload condition presets', () => {
    it.each<[string, WorkloadConditionRow[], ReturnType<typeof conditionsFromRows>]>([
        [
            'a branch preset with its fixed event',
            [{ preset: 'branch_push', value: 'main' }],
            { conditions: { ref: 'refs/heads/main', event_name: 'push' } },
        ],
        [
            'a preset and a custom claim',
            [
                { preset: 'environment', value: 'production' },
                { preset: CUSTOM_CONDITION, claim: 'event_name', value: 'workflow_dispatch' },
            ],
            { conditions: { environment: 'production', event_name: 'workflow_dispatch' } },
        ],
        [
            // A half-filled branch preset must not save a policy that trusts every push.
            'a preset whose field is empty',
            [{ preset: 'branch_push', value: ' ' }],
            { conditions: {} },
        ],
        [
            'two rows that ask for different values of one claim',
            [
                { preset: 'branch_push', value: 'main' },
                { preset: CUSTOM_CONDITION, claim: 'event_name', value: 'schedule' },
            ],
            {
                conditions: { ref: 'refs/heads/main', event_name: 'push' },
                conflict: 'Two conditions ask for different values of Event.',
            },
        ],
    ])('turns %s into conditions', (_name, rows, result) => {
        expect(conditionsFromRows(rows, PROVIDER)).toEqual(result)
    })

    it.each<[string, Record<string, string>, WorkloadConditionRow[]]>([
        [
            'conditions that fit the presets as the preset rows',
            { ref: 'refs/heads/main', event_name: 'push', environment: 'production' },
            [
                { preset: 'branch_push', value: 'main' },
                { preset: 'environment', value: 'production' },
            ],
        ],
        [
            'conditions that fit no preset as custom rows',
            { ref: 'refs/tags/v1', event_name: 'push' },
            [
                { preset: CUSTOM_CONDITION, claim: 'ref', value: 'refs/tags/v1' },
                { preset: CUSTOM_CONDITION, claim: 'event_name', value: 'push' },
            ],
        ],
    ])('shows stored %s', (_name, conditions, rows) => {
        expect(rowsFromConditions(conditions, PROVIDER)).toEqual(rows)
    })

    it('starts a new policy with the default presets, in the order PostHog gives them', () => {
        const provider = { ...PROVIDER, default_presets: ['environment', 'branch_push'] } as WorkloadProviderApi

        expect(defaultConditionRows(provider)).toEqual([
            { preset: 'environment', value: 'production' },
            { preset: 'branch_push', value: 'main' },
        ])
    })

    it.each<[string, Record<string, string>, string[], string | undefined]>([
        ['no conditions', {}, [], 'Set these conditions: Environment'],
        ['only the required claim', { environment: 'production' }, [], 'Choose which runs can get a token'],
        [
            'the required claim and a run condition',
            { environment: 'production', ref: 'refs/heads/main' },
            [],
            undefined,
        ],
        [
            'only account claims',
            { environment: 'production', ref: 'refs/heads/main' },
            ['ref'],
            'Choose which runs can get a token',
        ],
        [
            'a claim without its companion',
            { environment: 'production', event_name: 'push' },
            [],
            'Event needs Branch or tag too. Why.',
        ],
    ])('checks a policy with %s', (_name, conditions, accountClaims, expected) => {
        const provider = {
            ...PROVIDER,
            required_condition_claims: ['environment'],
            account_condition_claims: accountClaims,
            condition_companions: [{ claims: ['event_name'], companions: ['ref'], reason: 'Why.' }],
        } as WorkloadProviderApi

        expect(conditionsError(conditions, provider)).toEqual(expected)
    })
})

describe('conditionsFromRows with free claims', () => {
    it.each(['constructor', 'toString'])('keeps a claim named %s, which plain objects inherit', (claim) => {
        const rows: WorkloadConditionRow[] = [{ preset: CUSTOM_CONDITION, claim, value: 'production' }]

        expect(conditionsFromRows(rows, null)).toEqual({ conditions: { [claim]: 'production' } })
    })

    it.each<[string, WorkloadConditionRow]>([
        ['a claim without a value', { preset: CUSTOM_CONDITION, claim: 'environment', value: ' ' }],
        ['a value without a claim', { preset: CUSTOM_CONDITION, claim: '', value: 'production' }],
    ])('refuses %s rather than dropping the row', (_name, row) => {
        expect(conditionsFromRows([row], null).conflict).toBe(
            'Fill in both the claim and its value, or remove the condition.'
        )
    })

    it('asks a custom issuer policy for at least one condition', () => {
        const provider = { ...PROVIDER, free_condition_claims: true, condition_claims: [] } as WorkloadProviderApi

        expect(conditionsError({}, provider)).toMatch(/^Add at least one condition\./)
        expect(conditionsError({ 'https://acme.example.com/env': 'production' }, provider)).toBeUndefined()
    })

    it('refuses a claim named __proto__ rather than dropping it', () => {
        const rows: WorkloadConditionRow[] = [{ preset: CUSTOM_CONDITION, claim: '__proto__', value: 'production' }]

        expect(conditionsFromRows(rows, null).conflict).toBe("A condition can't use a claim named __proto__.")
    })
})

describe('conditionLabel', () => {
    it.each([
        ['a labelled claim', { env: 'Environment' }, 'env', 'Environment'],
        ['an unlabelled claim', {}, 'env', 'env'],
        ['a claim named like an Object property', {}, 'constructor', 'constructor'],
        ['a claim named __proto__', {}, '__proto__', '__proto__'],
    ])('shows %s as text', (_name, labels: Record<string, string>, claim, expected) => {
        expect(conditionLabel(labels, claim)).toBe(expected)
    })
})
