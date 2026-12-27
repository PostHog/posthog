import type { AEOEngineSettingApi } from 'products/web_analytics/frontend/generated/api.schemas'

import { engineCadence } from './engineFrequency'

const setting = (
    engine: string,
    frequency: AEOEngineSettingApi['frequency'],
    { enabled = true, available = true } = {}
): AEOEngineSettingApi => ({ engine, notice: null, mode: 'web_search', enabled, available, frequency })

describe('engineCadence', () => {
    it.each([
        [
            'engines that are off',
            [setting('claude-web-search', 'weekly'), setting('openai-web-search', 'daily', { enabled: false })],
            [{ engine: 'claude-web-search', label: 'Weekly' }],
        ],
        [
            'engines this deployment cannot run',
            [setting('claude-web-search', 'daily'), setting('gemini-web-search', 'daily', { available: false })],
            [{ engine: 'claude-web-search', label: 'Daily' }],
        ],
        ['no engine running', [setting('claude-web-search', 'daily', { enabled: false })], []],
    ])('leaves out %s', (_name, settings, engines) => {
        expect(engineCadence(settings).engines).toEqual(engines)
    })

    it('lists each running engine with its own frequency', () => {
        expect(
            engineCadence([
                setting('claude-web-search', 'every_3_days'),
                setting('openai-web-search', 'weekly', { enabled: false }),
            ]).engines
        ).toEqual([{ engine: 'claude-web-search', label: 'Every 72 hours' }])
    })
})
