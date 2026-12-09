import { render, screen } from '@testing-library/react'

import { useMocks } from '~/mocks/jest'
import { initKeaTests } from '~/test/init'
import { FlagPropertyFilter, PropertyFilterType, PropertyOperator } from '~/types'

import { FlagDependencyFilterButton } from './FlagDependencyFilterButton'

describe('FlagDependencyFilterButton', () => {
    const dependency: FlagPropertyFilter = {
        key: '7',
        type: PropertyFilterType.Flag,
        value: true,
        operator: PropertyOperator.FlagEvaluatesTo,
    }

    test.each([
        ['labels the condition with the key of a flag the viewer may read', 200, 'checkout-redesign'],
        ['labels the condition with the flag id when the lookup is denied', 403, '7'],
    ])('%s', async (_name: string, status: number, expectedLabel: string) => {
        useMocks({
            get: {
                '/api/projects/:team_id/feature_flags/:id/': () => [status, { id: 7, key: 'checkout-redesign' }],
            },
        })
        initKeaTests()

        render(<FlagDependencyFilterButton property={dependency} />)

        expect(await screen.findByTitle(`${expectedLabel} = evaluates to true`)).toBeTruthy()
    })
})
