import { getAsyncFunctionHandler } from '../async-function-registry'
import { MinimalLogEntry } from '../types'
import './send-push-notification'

describe('sendPushNotification', () => {
    it('logs a mocked send without the notification content', () => {
        const logs: MinimalLogEntry[] = []

        const result = getAsyncFunctionHandler('sendPushNotification')!.mock(
            [
                {
                    integrationIds: [1, 2],
                    distinctId: 'test-person',
                    payload: {
                        title: 'Your code',
                        body: 'Use 482913 to sign in',
                        data: { link: 'https://example.com/x' },
                    },
                },
            ],
            logs
        )

        expect(result).toEqual({ success: true })
        expect(logs.map((log) => log.message)).toEqual([
            "Async function 'sendPushNotification' was mocked. A push notification would go to the person's devices on 2 apps.",
        ])
    })
})
