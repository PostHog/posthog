import { expectLogic } from 'kea-test-utils'

import { useMocks } from '~/mocks/jest'
import { initKeaTests } from '~/test/init'

import { personPushNotificationsLogic } from './personPushNotificationsLogic'

describe('personPushNotificationsLogic', () => {
    beforeEach(() => {
        initKeaTests()
    })

    test('a person the persons API cannot find shows no push notifications instead of failing', async () => {
        useMocks({
            get: { '/api/projects/:team_id/persons/:id/push_notifications/': () => [404, { detail: 'Not found.' }] },
        })
        const logic = personPushNotificationsLogic({ teamId: 997, personId: 'person-1' })
        logic.mount()

        await expectLogic(logic, () => void logic.values.pushNotifications)
            .toDispatchActions(['loadPushNotificationsSuccess'])
            .toNotHaveDispatchedActions(['loadPushNotificationsFailure'])
        expect(logic.values.pushNotifications).toEqual([])
    })
})
