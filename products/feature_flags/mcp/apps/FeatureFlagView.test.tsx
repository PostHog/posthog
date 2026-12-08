import { cleanup, render, screen } from '@testing-library/react'
import { type ReactElement, type ReactNode } from 'react'

import { type FeatureFlagData, FeatureFlagView, type ReleaseCondition } from './FeatureFlagView'

jest.mock(
    '@posthog/mcp-ui',
    () => ({
        formatDate: (value: string): string => value,
        DataTable: ({
            columns,
            data,
        }: {
            columns: Array<{ key: string; render: (row: unknown) => ReactNode }>
            data: unknown[]
        }): ReactElement => (
            <div>
                {data.map((row, i) => (
                    <div key={i}>
                        {columns.map((column) => (
                            <span key={column.key}>{column.render(row)}</span>
                        ))}
                    </div>
                ))}
            </div>
        ),
    }),
    { virtual: true }
)

jest.mock(
    '@posthog/quill',
    () => ({
        Badge: ({ children }: { children: ReactNode }): ReactElement => <span>{children}</span>,
        Callout: ({ children }: { children: ReactNode }): ReactElement => <div>{children}</div>,
        CalloutContent: ({ children }: { children: ReactNode }): ReactElement => <div>{children}</div>,
        CalloutDescription: ({ children }: { children: ReactNode }): ReactElement => <div>{children}</div>,
        Card: ({ children }: { children: ReactNode }): ReactElement => <div>{children}</div>,
        CardContent: ({ children }: { children: ReactNode }): ReactElement => <div>{children}</div>,
        Heading: ({ children }: { children: ReactNode }): ReactElement => <h2>{children}</h2>,
        Progress: (): null => null,
        Separator: (): ReactElement => <hr />,
        Text: ({ children }: { children: ReactNode }): ReactElement => <span>{children}</span>,
        Tooltip: ({ children }: { children: ReactNode }): ReactElement => <>{children}</>,
        TooltipContent: ({ children }: { children: ReactNode }): ReactElement => <span>{children}</span>,
        TooltipProvider: ({ children }: { children: ReactNode }): ReactElement => <>{children}</>,
        TooltipTrigger: ({ render }: { render: ReactElement }): ReactElement => render,
        cn: (...classes: unknown[]): string => classes.filter(Boolean).join(' '),
    }),
    { virtual: true }
)

const flagWith = (groups: ReleaseCondition[]): FeatureFlagData => ({
    id: 7,
    key: 'new-checkout',
    name: 'New checkout',
    active: true,
    filters: { groups },
    _posthogUrl: 'https://us.posthog.com/project/1/feature_flags/7',
})

const emailCondition: ReleaseCondition = {
    properties: [{ key: 'email', value: '@posthog.com', operator: 'icontains', type: 'person' }],
    rollout_percentage: 50,
}

describe('FeatureFlagView', () => {
    afterEach(cleanup)

    it.each<{ label: string; group: ReleaseCondition }>([
        { label: 'no rollout_percentage', group: { properties: [] } },
        { label: 'a null rollout_percentage', group: { properties: [], rollout_percentage: null } },
    ])('shows a condition with $label as a full rollout, the way flags evaluate it', ({ group }) => {
        render(<FeatureFlagView flag={flagWith([group])} />)

        expect(screen.getByText('100%')).toBeTruthy()
        expect(screen.queryAllByText(/NaN|null|undefined/)).toHaveLength(0)
    })

    it('labels a last condition with no properties key as the catch-all', () => {
        render(<FeatureFlagView flag={flagWith([emailCondition, { rollout_percentage: 20 }])} />)

        expect(screen.getByText('Else (everyone)')).toBeTruthy()
        expect(screen.getByText('20%')).toBeTruthy()
    })

    it('says it shows no targeting for a flag that uses rules', () => {
        render(<FeatureFlagView flag={{ ...flagWith([]), filters: { version: 2 } }} />)

        expect(screen.getByText("This card doesn't show targeting for flags that use rules.")).toBeTruthy()
        expect(screen.queryByText('Release conditions')).toBeNull()
    })

    it.each<{ label: string; flag: Partial<FeatureFlagData>; shown: string }>([
        {
            label: 'its value',
            flag: { filters: { groups: [], payloads: { true: '{"backgroundColor": "#1d4aff"}' } } },
            shown: '"backgroundColor": "#1d4aff"',
        },
        {
            label: 'that an encrypted value is hidden',
            flag: { has_encrypted_payloads: true, filters: { payloads: { true: 'encrypted' } } },
            shown: "The value is encrypted, so this card can't show it.",
        },
        {
            label: 'that apps read null while it is off',
            flag: { active: false, filters: { payloads: { true: '{"bannerText": null}' } } },
            shown: "The flag is off, so apps read null until it's turned on.",
        },
    ])('shows a remote config flag with $label instead of release conditions', ({ flag, shown }) => {
        render(<FeatureFlagView flag={{ ...flagWith([emailCondition]), is_remote_configuration: true, ...flag }} />)

        expect(screen.getByText(shown, { exact: false })).toBeTruthy()
        expect(screen.queryByText('Release conditions')).toBeNull()
    })

    it('says a group flag targets groups and where it evaluates', () => {
        const flag = flagWith([emailCondition])
        render(
            <FeatureFlagView
                flag={{
                    ...flag,
                    evaluation_runtime: 'server',
                    filters: { ...flag.filters, aggregation_group_type_index: 0 },
                }}
            />
        )

        expect(screen.getByText('Targets groups, not people')).toBeTruthy()
        expect(screen.getByText('Evaluates on the server only')).toBeTruthy()
        expect(screen.getByText('50% of matching groups will see this flag')).toBeTruthy()
    })

    it('says which sets target people when a group flag has a set aggregated on people', () => {
        const flag = flagWith([emailCondition, { ...emailCondition, aggregation_group_type_index: null }])
        render(<FeatureFlagView flag={{ ...flag, filters: { ...flag.filters, aggregation_group_type_index: 0 } }} />)

        expect(screen.getByText('Targets people in some sets and groups in others')).toBeTruthy()
        expect(screen.queryByText('Targets groups, not people')).toBeNull()
        expect(screen.getByText('50% of matching groups will see this flag')).toBeTruthy()
        expect(screen.getByText('50% of matching users will see this flag')).toBeTruthy()
    })

    it('says a flag targets groups when every set aggregates on a group', () => {
        render(<FeatureFlagView flag={flagWith([{ ...emailCondition, aggregation_group_type_index: 1 }])} />)

        expect(screen.getByText('Targets groups, not people')).toBeTruthy()
        expect(screen.getByText('50% of matching groups will see this flag')).toBeTruthy()
    })

    it('dims the conditions of a flag that is off and says nobody gets it', () => {
        render(<FeatureFlagView flag={{ ...flagWith([emailCondition]), active: false }} />)

        expect(screen.getByText("The flag is off, so nobody gets it until it's turned on.")).toBeTruthy()
    })

    it('says nothing about being off for a flag that is on', () => {
        render(<FeatureFlagView flag={flagWith([emailCondition])} />)

        expect(screen.queryByText("The flag is off, so nobody gets it until it's turned on.")).toBeNull()
    })

    it('says a flag with no release conditions matches nobody', () => {
        render(<FeatureFlagView flag={flagWith([])} />)

        expect(screen.getByText('This flag has no release conditions, so it matches nobody.')).toBeTruthy()
    })

    it('says only people who opt in get an early access flag with no release conditions', () => {
        render(<FeatureFlagView flag={{ ...flagWith([]), filters: { groups: [], feature_enrollment: true } }} />)

        expect(
            screen.getByText(
                'This flag has no release conditions, so only people who opt in through early access get it.'
            )
        ).toBeTruthy()
        expect(screen.queryByText('This flag has no release conditions, so it matches nobody.')).toBeNull()
    })

    it('shows no conditions section when the response has no filters', () => {
        render(<FeatureFlagView flag={{ ...flagWith([]), filters: undefined }} />)

        expect(screen.queryByText('Release conditions')).toBeNull()
    })

    it.each<{ label: string; last_called_at?: string | null; shown: string | null }>([
        { label: 'a flag no code has called', last_called_at: null, shown: 'Not called yet' },
        { label: 'a called flag', last_called_at: '2026-12-01T05:00:00Z', shown: 'Last called 2026-12-01T05:00:00Z' },
        { label: 'a response without the field', shown: null },
    ])('shows when $label was last called', ({ last_called_at, shown }) => {
        const flag = flagWith([emailCondition])
        render(<FeatureFlagView flag={last_called_at === undefined ? flag : { ...flag, last_called_at }} />)

        if (shown) {
            expect(screen.getByText(shown)).toBeTruthy()
        } else {
            expect(screen.queryByText(/called/)).toBeNull()
        }
    })

    it.each<{ label: string; flag: Partial<FeatureFlagData>; shown: string }>([
        {
            label: 'its name',
            flag: { experiment_set: [3], experiment_set_metadata: [{ id: 3, name: 'Checkout test' }] },
            shown: 'This flag belongs to the experiment "Checkout test". Changing the flag changes the experiment.',
        },
        {
            label: 'only its ID',
            flag: { experiment_set: [3] },
            shown: 'This flag belongs to an experiment. Changing the flag changes the experiment.',
        },
    ])('names the experiment a flag belongs to from $label', ({ flag, shown }) => {
        render(<FeatureFlagView flag={{ ...flagWith([emailCondition]), ...flag }} />)

        expect(screen.getByText(shown)).toBeTruthy()
    })

    it.each<{ label: string; flag: Partial<FeatureFlagData>; shown: string }>([
        { label: 'its value', flag: {}, shown: '"theme": "dark"' },
        {
            label: 'that it is encrypted',
            flag: { has_encrypted_payloads: true },
            shown: "The payload is encrypted, so this card can't show it.",
        },
    ])('shows the payload of a boolean flag with $label', ({ flag, shown }) => {
        const base = flagWith([emailCondition])
        render(
            <FeatureFlagView
                flag={{ ...base, ...flag, filters: { ...base.filters, payloads: { true: '{"theme": "dark"}' } } }}
            />
        )

        expect(screen.getByText(shown, { exact: false })).toBeTruthy()
    })

    it('shows each variant payload in the variants table', () => {
        const base = flagWith([emailCondition])
        render(
            <FeatureFlagView
                flag={{
                    ...base,
                    filters: {
                        ...base.filters,
                        multivariate: {
                            variants: [
                                { key: 'control', rollout_percentage: 50 },
                                { key: 'test', rollout_percentage: 50 },
                            ],
                        },
                        payloads: { test: '{"color": "blue"}' },
                    },
                }}
            />
        )

        expect(screen.getByText('Payloads')).toBeTruthy()
        expect(screen.getByText('"color": "blue"', { exact: false })).toBeTruthy()
        expect(screen.queryByText('Payload')).toBeNull()
    })

    it('shows the conditions of a flag stored with an empty multivariate object', () => {
        const base = flagWith([emailCondition])
        render(<FeatureFlagView flag={{ ...base, filters: { ...base.filters, multivariate: {} } }} />)

        expect(screen.getByText('50% of matching users will see this flag')).toBeTruthy()
        expect(screen.queryByText('Variants')).toBeNull()
    })

    it('says a remote config has no value yet instead of showing null', () => {
        render(<FeatureFlagView flag={{ ...flagWith([]), is_remote_configuration: true, filters: { payloads: {} } }} />)

        expect(screen.getByText('No value is set yet, so apps read null.')).toBeTruthy()
        expect(screen.queryByText('null')).toBeNull()
    })

    it.each<{ label: string; condition: Record<string, unknown>; shown: string }>([
        {
            label: 'its name',
            condition: { key: 'id', type: 'cohort', value: 5, operator: 'in', cohort_name: 'Power users' },
            shown: 'Power users',
        },
        {
            label: 'its ID when the name is missing',
            condition: { key: 'id', type: 'cohort', value: 5 },
            shown: 'Cohort 5',
        },
        {
            label: 'a deleted marker',
            condition: { key: 'id', type: 'cohort', value: 5, cohort_name: 'Power users', cohort_deleted: true },
            shown: 'Power users (deleted)',
        },
    ])('shows a cohort condition with $label', ({ condition, shown }) => {
        render(<FeatureFlagView flag={flagWith([{ properties: [condition as never], rollout_percentage: 100 }])} />)

        expect(screen.getByText(shown)).toBeTruthy()
        expect(screen.getByText('in')).toBeTruthy()
        expect(screen.queryByText('id')).toBeNull()
    })

    it('says no flag has the key when the lookup by key finds none', () => {
        render(<FeatureFlagView flag={{ found: false, key: 'new-checkout' } as FeatureFlagData} />)

        expect(screen.getByText('No feature flag has this key in this project.')).toBeTruthy()
        expect(screen.queryByText('Inactive')).toBeNull()
    })

    it('shows no rules line for a flag in the classic format', () => {
        render(<FeatureFlagView flag={flagWith([emailCondition])} />)

        expect(screen.queryByText("This card doesn't show targeting for flags that use rules.")).toBeNull()
    })
})
