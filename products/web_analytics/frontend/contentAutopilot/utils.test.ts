import { AI_LAB_SHADES, MAIN_LAB_SHADE } from 'lib/components/BrandMark/aiLabShades'

import type { AEOPromptEngineCheckApi } from '../generated/api.schemas'
import { EXAMPLE_PROMPTS } from './contentAutopilotStoryFixtures'
import { engineColor, engineMark, promptSearches, settingsEngines } from './utils'

describe('utils', () => {
    describe('engine identity', () => {
        it.each([
            ['claude-web-search', 'Claude', AI_LAB_SHADES.Anthropic[MAIN_LAB_SHADE]],
            ['openai-web-search', 'OpenAI', AI_LAB_SHADES.OpenAI[MAIN_LAB_SHADE]],
            ['openai-no-search', 'OpenAI', AI_LAB_SHADES.OpenAI[MAIN_LAB_SHADE - 1]],
            ['chatgpt-app', 'OpenAI', AI_LAB_SHADES.OpenAI[MAIN_LAB_SHADE + 1]],
            ['google-ai-mode', 'Google', AI_LAB_SHADES.Google[MAIN_LAB_SHADE + 2]],
            ['gemini-google-search', 'Gemini', AI_LAB_SHADES.Google[MAIN_LAB_SHADE]],
            ['gemini-no-search', 'Gemini', AI_LAB_SHADES.Google[MAIN_LAB_SHADE - 1]],
            ['perplexity-web-search', 'Perplexity', undefined],
            ['exa-answer', 'Unbranded model', undefined],
        ])('gives %s the %s mark and color %s', (engine, mark, color) => {
            expect([engineMark(engine), engineColor(engine)]).toEqual([mark, color])
        })

        it.each([
            ['OpenAI', ['openai-web-search', 'openai-no-search', 'chatgpt-app']],
            [
                'Google',
                ['gemini-google-search', 'gemini-no-search', 'gemini-app', 'google-ai-mode', 'google-ai-overview'],
            ],
        ])('gives every %s engine its own color', (_, engines) => {
            expect(new Set(engines.map(engineColor)).size).toBe(engines.length)
        })
    })

    describe('settingsEngines', () => {
        it.each([
            ['an offered engine that is off', 'claude-web-search', false, true, true],
            ['a retired engine that is off', 'exa-answer', false, true, false],
            ['a retired engine the project runs', 'perplexity-web-search', true, true, true],
            ['a retired engine this deployment cannot run', 'openai-no-search', true, false, false],
        ])('lists %s: %s', (_name, engine, enabled, available, listed) => {
            expect(settingsEngines([{ engine, enabled, available }]).length === 1).toBe(listed)
        })
    })

    describe('promptSearches', () => {
        const check = (engine: string, search_queries: string[]): AEOPromptEngineCheckApi => ({
            ...EXAMPLE_PROMPTS[0].latest_checks[0],
            engine,
            search_queries,
        })

        it.each<[string, AEOPromptEngineCheckApi[], { primary: string | null; distinct: number }]>([
            ['no searches', [], { primary: null, distinct: 0 }],
            [
                'the search most engines ran wins, case ignored',
                [
                    check('openai-web-search', ['Best session replay', 'replay pricing']),
                    check('claude-web-search', ['best session replay']),
                ],
                { primary: 'best session replay', distinct: 2 },
            ],
            [
                'blank and repeated searches are skipped',
                [check('claude-web-search', ['  ', 'Same', 'same '])],
                { primary: 'Same', distinct: 1 },
            ],
            [
                'one engine, first search',
                [check('claude-web-search', ['first', 'second'])],
                { primary: 'first', distinct: 2 },
            ],
        ])('picks the search to show with %s', (_name, latest_checks, expected) => {
            const result = promptSearches({ latest_checks })
            expect({ primary: result.primary, distinct: result.distinct }).toEqual(expected)
        })
    })
})
