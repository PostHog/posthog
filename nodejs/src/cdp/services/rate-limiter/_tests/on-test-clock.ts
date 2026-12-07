import { RedisV2 } from '~/common/redis/redis-v2'

// The limiter's script reads the time from Redis, which a test cannot freeze. This client answers
// TIME from Date.now instead, so a test that freezes Date.now also stops the bucket's refill.
const limiterTimeCall = "redis.call('TIME')"

export const onTestClock = (redis: RedisV2): RedisV2 => ({
    ...redis,
    useClient: (options, callback) =>
        redis.useClient(options, (client) =>
            callback(
                new Proxy(client, {
                    get: (target, property, receiver) =>
                        property === 'eval'
                            ? (script: string, ...args: [number, ...string[]]) => {
                                  if (!script.includes(limiterTimeCall)) {
                                      throw new Error('The limiter script no longer reads the time from Redis')
                                  }
                                  const nowMs = Date.now()
                                  const time = `{'${Math.floor(nowMs / 1000)}', '${(nowMs % 1000) * 1000}'}`
                                  return target.eval(script.replace(limiterTimeCall, time), ...args)
                              }
                            : Reflect.get(target, property, receiver),
                })
            )
        ),
})
