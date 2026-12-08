import { randomUUID } from 'crypto'
import { Pool } from 'pg'
import { register } from 'prom-client'

import { createExampleInvocation } from '~/cdp/_tests/fixtures'
import { getDefaultCdpConfig } from '~/cdp/config'

import { DeliveryFence } from './delivery-fence'
import { MessageDelivery } from './message-delivery'
import { SesSendOutcome } from './ses-transport'

const fenceCount = async (result: string): Promise<number> => {
    const { values } = await register.getSingleMetric('cdp_email_delivery_fence_total')!.get()
    return values.find((value) => value.labels.mode === 'shadow' && value.labels.result === result)?.value ?? 0
}

describe('DeliveryFence', () => {
    let pool: Pool

    beforeAll(() => {
        const schema = `missing_${randomUUID().replace(/-/g, '')}`
        pool = new Pool({
            connectionString: `${getDefaultCdpConfig().CYCLOTRON_NODE_DATABASE_URL}?options=${encodeURIComponent(`-c search_path=${schema}`)}`,
            connectionTimeoutMillis: 1_000,
        })
    })

    afterAll(async () => {
        await pool.end()
    })

    it('sends a shadow email with files straight to SES, so the record cannot spend its attachment deadline', async () => {
        const invocation = createExampleInvocation({ team_id: 2, id: 'function-1' })
        const fence = new DeliveryFence(new MessageDelivery({ pool }), { shadowTeams: '2' })
        const before = { skipped: await fenceCount('skipped_files'), failed: await fenceCount('claim_failed') }
        const tokens: (string | null)[] = []

        const fenced = await fence.send(invocation, undefined, { isTest: false, withFiles: true }, (token) => {
            tokens.push(token)
            return Promise.resolve<SesSendOutcome>({ kind: 'accepted', messageId: 'ses-message-1' })
        })

        expect({
            fenced,
            tokens,
            skipped: (await fenceCount('skipped_files')) - before.skipped,
            claimFailed: (await fenceCount('claim_failed')) - before.failed,
        }).toEqual({
            fenced: { kind: 'outcome', outcome: { kind: 'accepted', messageId: 'ses-message-1' } },
            tokens: [null],
            skipped: 1,
            claimFailed: 0,
        })
    })
})
