import type { AEOEngineSettingApi } from 'products/web_analytics/frontend/generated/api.schemas'

import { engineCadence } from './engineFrequency'

const setting = (
    engine: string,
    frequency: AEOEngineSettingApi['frequency'],
    { enabled = true, available = true } = {}
): AEOEngineSettingApi => ({ engine, mode: 'web_search', enabled, available, frequency })

describe('engineCadence', () => {
    it.each([
        [
            'one shared frequency',
            [setting('claude-web-search', 'daily'), setting('openai-web-search', 'daily')],
            'Daily',
        ],
        [
            'frequencies that differ',
            [setting('claude-web-search', 'daily'), setting('openai-web-search', 'weekly')],
            'Varies',
        ],
        [
            'only the engines that run',
            [
                setting('claude-web-search', 'weekly'),
                setting('openai-web-search', 'daily', { enabled: false }),
                setting('gemini-web-search', 'daily', { available: false }),
            ],
            'Weekly',
        ],
        ['no engine running', [setting('claude-web-search', 'daily', { enabled: false })], null],
    ])('summarizes %s', (_name, settings, summary) => {
        expect(engineCadence(settings).summary).toEqual(summary)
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
