import { cleanup, render, screen } from '@testing-library/react'
import { type ReactElement, type ReactNode } from 'react'

import { type FeatureFlagData, FeatureFlagView, type ReleaseCondition } from './FeatureFlagView'

jest.mock('@posthog/mcp-ui', () => ({ formatDate: (value: string): string => value }), { virtual: true })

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

    it('shows no rules line for a flag in the classic format', () => {
        render(<FeatureFlagView flag={flagWith([emailCondition])} />)

        expect(screen.queryByText("This card doesn't show targeting for flags that use rules.")).toBeNull()
    })
})
