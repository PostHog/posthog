import { render } from '@testing-library/react'

import { ActivityLogItem } from 'lib/components/ActivityLog/humanizeActivity'

import { ActivityScope } from '~/types'

import { personalAPIKeyActivityDescriber } from './activityDescriptions'

describe('personalAPIKeyActivityDescriber', () => {
    const makeLogItem = (userType: string): ActivityLogItem => ({
        user: { first_name: 'Grace', last_name: 'Hopper', email: 'grace@example.com' },
        activity: 'created',
        created_at: '2026-06-04T00:00:00Z',
        scope: ActivityScope.PERSONAL_API_KEY,
        detail: {
            merge: null,
            trigger: null,
            changes: null,
            name: 'phx_...abcd',
            context: {
                organization_name: 'Analytics Inc',
                user_name: 'Deploy',
                user_type: userType,
            },
        },
    })

    it.each([
        ['service_account', 'Grace Hopper created API key phx_...abcd of service account Deploy for Analytics Inc'],
        ['human', 'Grace Hopper created personal API key phx_...abcd for Analytics Inc'],
    ])('names the key owner only for a %s key', (userType, expected) => {
        const { description } = personalAPIKeyActivityDescriber(makeLogItem(userType))
        expect(render(description as JSX.Element).container.textContent).toBe(expected)
    })
})
