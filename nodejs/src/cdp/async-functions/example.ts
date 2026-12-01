import { DateTime } from 'luxon'

import { registerAsyncFunction } from '../async-function-registry'

registerAsyncFunction('foobar', {
    execute: async (args, _context, result) => {
        const [foo, bar, baz] = args as [string | undefined, Record<'key', number> | undefined, string | undefined]

        await new Promise((resolve) => setTimeout(resolve, bar?.['key'] || 100))

        result.logs.push({
            level: 'info',
            timestamp: DateTime.now(),
            message: `Executed async function 'foobar' with arguments: foo=${foo}, bar=${JSON.stringify(bar)}, baz=${baz}`,
        })

        result.invocation.state.vmState?.stack.push(null)
    },
    mock: (args, logs) => {
        logs.push({
            level: 'info',
            timestamp: DateTime.now(),
            message: `Async function 'foobar' was mocked with arguments:`,
        })
        logs.push({
            level: 'info',
            timestamp: DateTime.now(),
            message: `foobar('${args[0]}', ${JSON.stringify(args[1], null, 2)}, '${args[2]}')`,
        })

        return {
            status: 200,
            body: {},
        }
    },
})
