import { execFileSync } from 'child_process'

import { pushSendCurl } from './TransactionalPushApiExample'

describe('pushSendCurl', () => {
    it.each([['code'], ["it's"], ["x'; touch /tmp/pwned; echo '"]])(
        'passes the body to curl as one argument for the variable %s',
        (name) => {
            const curl = pushSendCurl('https://example.com', 1, 'tpl', [name])
            const argument = curl.slice(curl.indexOf("-d '") + 3)

            const parsed = execFileSync('bash', ['-c', `printf %s ${argument}`]).toString()

            expect(JSON.parse(parsed).message_data).toEqual({ [name]: '...' })
        }
    )
})
