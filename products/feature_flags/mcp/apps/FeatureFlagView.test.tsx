import { cleanup, render, screen } from '@testing-library/react'
import { type ReactElement, type ReactNode } from 'react'

import { type FeatureFlagData, FeatureFlagView } from './FeatureFlagView'

jest.mock('@posthog/mcp-ui', () => ({ formatDate: (value: string): string => value }), { virtual: true })

jest.mock(
    '@posthog/quill',
    () => ({
        Badge: ({ children }: { children: ReactNode }): ReactElement => <span>{children}</span>,
        Card: ({ children }: { children: ReactNode }): ReactElement => <div>{children}</div>,
        CardContent: ({ children }: { children: ReactNode }): ReactElement => <div>{children}</div>,
        Progress: (): null => null,
        Tooltip: ({ children }: { children: ReactNode }): ReactElement => <>{children}</>,
        TooltipContent: ({ children }: { children: ReactNode }): ReactElement => <span>{children}</span>,
        TooltipProvider: ({ children }: { children: ReactNode }): ReactElement => <>{children}</>,
        TooltipTrigger: ({ render }: { render: ReactElement }): ReactElement => render,
        cn: (...classes: unknown[]): string => classes.filter(Boolean).join(' '),
    }),
    { virtual: true }
)

type Group = NonNullable<FeatureFlagData['filters']>['groups'][number]

const flagWith = (groups: Group[]): FeatureFlagData => ({
    id: 7,
    key: 'new-checkout',
    name: 'New checkout',
    active: true,
    filters: { groups },
    _posthogUrl: 'https://us.posthog.com/project/1/feature_flags/7',
})

const emailCondition: Group = {
    properties: [{ key: 'email', value: '@posthog.com', operator: 'icontains', type: 'person' }],
    rollout_percentage: 50,
}

describe('FeatureFlagView', () => {
    afterEach(cleanup)

    it.each<{ label: string; group: Group }>([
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

    it('shows no rules line for a flag in the classic format', () => {
        render(<FeatureFlagView flag={flagWith([emailCondition])} />)

        expect(screen.queryByText("This card doesn't show targeting for flags that use rules.")).toBeNull()
    })
})
