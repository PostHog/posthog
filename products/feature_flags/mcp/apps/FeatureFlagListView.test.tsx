import { cleanup, render, screen } from '@testing-library/react'
import { type ReactElement, type ReactNode } from 'react'

import { FeatureFlagListView } from './FeatureFlagListView'
import { type ReleaseCondition } from './FeatureFlagView'

type Row = Record<string, unknown>
type Column = { key: string; render?: (row: Row) => ReactNode }

jest.mock(
    '@posthog/mcp-ui',
    () => ({
        formatDate: (value: string): string => value,
        ListDetailView: ({ renderList }: { renderList: (handleClick: () => void) => ReactNode }): ReactNode =>
            renderList(() => {}),
        DataTable: ({ columns, data }: { columns: Column[]; data: Row[] }): ReactElement => (
            <table>
                <tbody>
                    {data.map((row, i) => (
                        <tr key={i}>
                            {columns.map((column) => (
                                <td key={column.key}>{column.render ? column.render(row) : String(row[column.key])}</td>
                            ))}
                        </tr>
                    ))}
                </tbody>
            </table>
        ),
    }),
    { virtual: true }
)

jest.mock(
    '@posthog/quill',
    () => ({
        Badge: ({ children }: { children: ReactNode }): ReactElement => <span>{children}</span>,
        Button: ({ children }: { children: ReactNode }): ReactElement => <button>{children}</button>,
        Progress: (): null => null,
        Text: ({ children }: { children: ReactNode }): ReactElement => <span>{children}</span>,
        Tooltip: (): null => null,
        TooltipContent: (): null => null,
        TooltipProvider: (): null => null,
        TooltipTrigger: (): null => null,
        cn: (...classes: unknown[]): string => classes.filter(Boolean).join(' '),
    }),
    { virtual: true }
)

describe('FeatureFlagListView', () => {
    afterEach(cleanup)

    it.each<{ label: string; condition: ReleaseCondition }>([
        { label: 'no rollout_percentage', condition: { properties: [] } },
        { label: 'a null rollout_percentage', condition: { properties: [], rollout_percentage: null } },
    ])('shows a flag whose first condition has $label as a full rollout', ({ condition }) => {
        render(
            <FeatureFlagListView
                data={{
                    count: 1,
                    next: null,
                    previous: null,
                    results: [
                        {
                            id: 7,
                            key: 'new-checkout',
                            name: 'New checkout',
                            active: true,
                            filters: { groups: [condition] },
                        },
                    ],
                }}
            />
        )

        expect(screen.getByText('100%')).toBeTruthy()
        expect(screen.queryAllByText(/NaN|null|undefined/)).toHaveLength(0)
    })

    it('shows a remote config flag as remote config instead of a rollout', () => {
        const condition = { properties: [], rollout_percentage: 100 }
        render(
            <FeatureFlagListView
                data={{
                    count: 1,
                    next: null,
                    previous: null,
                    results: [
                        {
                            id: 8,
                            key: 'app-theme',
                            name: 'App theme colors',
                            active: true,
                            is_remote_configuration: true,
                            filters: { groups: [condition] },
                        },
                    ],
                }}
            />
        )

        expect(screen.getByText('Remote config')).toBeTruthy()
        expect(screen.queryByText('100%')).toBeNull()
    })
})
