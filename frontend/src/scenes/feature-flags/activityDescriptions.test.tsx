import { cleanup, render, waitFor } from '@testing-library/react'
import { Provider } from 'kea'

import { ActivityLogItem } from 'lib/components/ActivityLog/humanizeActivity'

import { useMocks } from '~/mocks/jest'
import { initKeaTests } from '~/test/init'
import { ActivityScope, FeatureFlagFilters, PropertyFilterType, PropertyOperator } from '~/types'

import { flagActivityDescriber } from './activityDescriptions'

const filtersAt = (rolloutPercentage: number): FeatureFlagFilters => ({
    groups: [
        {
            properties: [
                {
                    type: PropertyFilterType.Flag,
                    key: '42',
                    operator: PropertyOperator.FlagEvaluatesTo,
                    value: true,
                },
            ],
            rollout_percentage: rolloutPercentage,
        },
    ],
    multivariate: null,
})

describe('flagActivityDescriber', () => {
    afterEach(() => {
        cleanup()
    })

    it.each([
        ['description', (change: ReturnType<typeof flagActivityDescriber>) => change.description],
        ['expanded view', (change: ReturnType<typeof flagActivityDescriber>) => change.expandedView?.content],
    ])('names a flag dependency from the project of the entry in the %s', async (_name, part) => {
        initKeaTests()
        const keyIn = (projectId: unknown): string | undefined =>
            projectId === '22' ? 'other-project-flag' : undefined
        useMocks({
            get: {
                '/api/projects/:team/feature_flags/:id/': (req) =>
                    keyIn(req.params.team) ? [200, { id: 42, key: keyIn(req.params.team) }] : [404, {}],
            },
            post: {
                '/api/projects/:team/feature_flags/bulk_keys/': (req) => [
                    200,
                    { keys: keyIn(req.params.team) ? { '42': keyIn(req.params.team) } : {} },
                ],
            },
        })
        const logItem: ActivityLogItem = {
            activity: 'updated',
            created_at: '2026-03-01T00:00:00Z',
            scope: ActivityScope.FEATURE_FLAG,
            item_id: '1234',
            team_id: 22,
            detail: {
                name: 'dependent',
                merge: null,
                trigger: null,
                changes: [
                    {
                        type: ActivityScope.FEATURE_FLAG,
                        action: 'changed',
                        field: 'filters',
                        before: filtersAt(100),
                        after: filtersAt(50),
                    },
                ],
            },
        }

        const { container } = render(<Provider>{part(flagActivityDescriber(logItem))}</Provider>)

        // The description truncates its visible text and carries the whole label in a title attribute.
        await waitFor(() => expect(container.innerHTML).toContain('other-project-flag'))
    })
})
