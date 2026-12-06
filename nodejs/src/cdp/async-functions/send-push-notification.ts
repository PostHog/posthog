import { DateTime } from 'luxon'

import { CyclotronInvocationQueueParametersSendPushNotificationSchema } from '~/cdp/schema/cyclotron'

import { registerAsyncFunction } from '../async-function-registry'

registerAsyncFunction('sendPushNotification', {
    execute: (args, _context, result) => {
        result.invocation.queueParameters = CyclotronInvocationQueueParametersSendPushNotificationSchema.parse({
            ...args[0],
            type: 'sendPushNotification',
        })
    },

    // The rendered title, body and data can hold a login code or a link, and test logs reach the browser.
    mock: (args, logs) => {
        const integrationIds: unknown = args[0]?.integrationIds
        const appCount = Array.isArray(integrationIds) ? integrationIds.length : 0
        logs.push({
            level: 'info',
            timestamp: DateTime.now(),
            message: `Async function 'sendPushNotification' was mocked. A push notification would go to the person's devices on ${appCount} ${appCount === 1 ? 'app' : 'apps'}.`,
        })

        return {
            success: true,
        }
    },
})
