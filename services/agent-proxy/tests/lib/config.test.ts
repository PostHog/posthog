import { afterEach, describe, expect, it, vi } from 'vitest'

import { loadConfig } from '@/lib/config.js'

describe('loadConfig', () => {
    afterEach(() => {
        vi.unstubAllEnvs()
    })

    it.each([
        ['a single secret', 'only-secret', 'only-secret'],
        ['the first entry of a rotation list', 'new-secret,old-secret', 'new-secret'],
        ['a padded first entry', ' new-secret , old-secret', 'new-secret'],
        ['the first non-empty entry', ',old-secret', 'old-secret'],
    ])('sends %s as the callback secret', (_name, raw, expected) => {
        vi.stubEnv('AGENT_PROXY_CALLBACK_SECRET', raw)

        expect(loadConfig().agentProxyCallbackSecret).toBe(expected)
    })
})
