import { Counter } from 'prom-client'

import { RedisV2 } from '~/common/redis/redis-v2'
import { logger } from '~/common/utils/logger'

import { SesSentMessage } from './helpers/ses'

const SENT_MESSAGES_TTL_SECONDS = 24 * 60 * 60
const SENT_MESSAGES_TIMEOUT_MS = 500
const SENT_MESSAGES_SCRIPT = `
local added = redis.call('SADD', KEYS[1], ARGV[1])
redis.call('EXPIRE', KEYS[1], ARGV[2])
if added == 0 then
    return 0
end
return redis.call('SCARD', KEYS[1])
`

export const emailRepeatSendsCounter = new Counter({
    name: 'email_tracking_repeat_sends_total',
    help: 'Provider messages whose message id an earlier provider message already carried (repeat), and provider messages Redis could not check (unchecked)',
    labelNames: ['outcome'],
})

const providerMessagesSoFar = async (redis: RedisV2, message: SesSentMessage): Promise<number | null> => {
    let timer: NodeJS.Timeout | undefined
    const count = await Promise.race([
        redis
            .useClient(
                { name: 'email-repeat-sends', failOpen: true },
                (client) =>
                    client.eval(
                        SENT_MESSAGES_SCRIPT,
                        1,
                        `@posthog/email-sent-messages/{${message.teamId}:${message.messageTag}}`,
                        message.sesMessageId,
                        SENT_MESSAGES_TTL_SECONDS
                    ) as Promise<number>
            )
            .catch(() => null),
        new Promise<null>((resolve) => {
            timer = setTimeout(() => resolve(null), SENT_MESSAGES_TIMEOUT_MS)
        }),
    ])
    clearTimeout(timer)
    return count
}

export const countRepeatSends = async (redis: RedisV2 | null, messages: SesSentMessage[]): Promise<void> => {
    if (!redis) {
        return
    }
    await Promise.all(
        messages.map(async (message) => {
            const providerMessages = await providerMessagesSoFar(redis, message)
            if (providerMessages === null) {
                emailRepeatSendsCounter.inc({ outcome: 'unchecked' })
                return
            }
            if (providerMessages > 1) {
                emailRepeatSendsCounter.inc({ outcome: 'repeat' })
                logger.warn('[EmailRepeatSends] An email message id was sent again', {
                    team_id: message.teamId,
                    function_id: message.functionId,
                    action_id: message.actionId,
                    message_id: message.messageTag,
                    ses_message_id: message.sesMessageId,
                    provider_messages: providerMessages,
                })
            }
        })
    )
}
