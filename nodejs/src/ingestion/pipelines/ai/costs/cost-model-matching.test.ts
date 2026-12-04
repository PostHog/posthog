import { Properties } from '~/plugin-scaffold'

import {
    CostModelSource,
    compareModelNames,
    findCostFromModel,
    getNewModelName,
    requireSpecialCost,
} from './cost-model-matching'
import type { ModelCostRow } from './providers/types'

jest.mock('./providers', () => {
    const gatewayCostsByModel = {
        'openai/gpt-4': {
            model: 'openai/gpt-4',
            cost: {
                default: { prompt_token: 0.00004, completion_token: 0.00008 },
                openai: { prompt_token: 0.00003, completion_token: 0.00006 },
            },
        },
        'openai/gpt-4o-mini': {
            model: 'openai/gpt-4o-mini',
            cost: {
                default: { prompt_token: 0.0000002, completion_token: 0.0000007 },
                openai: { prompt_token: 0.00000015, completion_token: 0.0000006 },
            },
        },
        // Mirrors the synced book's real gemini-3-flash-preview row: priority is a literal
        // "-priority" key, not "-fast" as on openai.
        'google/gemini-3-flash-preview': {
            model: 'google/gemini-3-flash-preview',
            cost: {
                default: { prompt_token: 0.0000005, completion_token: 0.000003 },
                'google-ai-studio': { prompt_token: 0.0000005, completion_token: 0.000003 },
                'google-ai-studio-priority': { prompt_token: 0.0000009, completion_token: 0.0000054 },
            },
        },
        // Mirrors the synced book's real gpt-5-mini row.
        'openai/gpt-5-mini': {
            model: 'openai/gpt-5-mini',
            cost: {
                default: { prompt_token: 0.0000003, completion_token: 0.0000024 },
                openai: { prompt_token: 0.00000025, completion_token: 0.000002, web_search: 0.01 },
                'openai-flex': { prompt_token: 0.000000125, completion_token: 0.000001, web_search: 0.01 },
                'openai-fast': { prompt_token: 0.0000005, completion_token: 0.000004 },
            },
        },
        'anthropic/claude-3.5-sonnet': {
            model: 'anthropic/claude-3.5-sonnet',
            cost: {
                default: {
                    prompt_token: 0.000004,
                    completion_token: 0.000018,
                },
                anthropic: {
                    prompt_token: 0.000003,
                    completion_token: 0.000015,
                    cache_read_token: 3e-7,
                    cache_write_token: 0.00000375,
                },
            },
        },
        'anthropic/claude-bedrock-profile-test': {
            model: 'anthropic/claude-bedrock-profile-test',
            cost: {
                default: { prompt_token: 0.000001, completion_token: 0.000002 },
                'amazon-bedrock-claude-on-aws': {
                    prompt_token: 0.000003,
                    completion_token: 0.000004,
                },
                'amazon-bedrock-global': {
                    prompt_token: 0.000005,
                    completion_token: 0.000006,
                },
                'amazon-bedrock-us-east-1': {
                    prompt_token: 0.000007,
                    completion_token: 0.000008,
                },
                anthropic: { prompt_token: 0.000009, completion_token: 0.00001 },
            },
        },
        'anthropic/claude-bedrock-arn-test': {
            model: 'anthropic/claude-bedrock-arn-test',
            cost: {
                default: { prompt_token: 0.000011, completion_token: 0.000012 },
                'amazon-bedrock-claude-on-aws': {
                    prompt_token: 0.000013,
                    completion_token: 0.000014,
                },
                'amazon-bedrock-us-east-1': {
                    prompt_token: 0.000015,
                    completion_token: 0.000016,
                },
                'amazon-bedrock-us-west-2': {
                    prompt_token: 0.000017,
                    completion_token: 0.000018,
                },
            },
        },
        'google/gemini-2.5-pro-preview': {
            model: 'google/gemini-2.5-pro-preview',
            cost: {
                default: {
                    prompt_token: 0.0000015,
                    completion_token: 0.000012,
                },
                'google-ai-studio': {
                    prompt_token: 0.00000125,
                    completion_token: 0.00001,
                    cache_read_token: 3.1e-7,
                },
            },
        },
    }

    const manualCostsByModel = {
        'gpt-3.5-turbo': {
            model: 'gpt-3.5-turbo',
            cost: {
                default: { prompt_token: 0.0000005, completion_token: 0.0000015 },
                openai: { prompt_token: 0.0000005, completion_token: 0.0000015 },
            },
        },
        'claude-2': {
            model: 'claude-2',
            cost: {
                default: { prompt_token: 0.000008, completion_token: 0.000024 },
                anthropic: { prompt_token: 0.000008, completion_token: 0.000024 },
            },
        },
        'claude-3-5-sonnet': {
            model: 'claude-3-5-sonnet',
            cost: {
                default: {
                    prompt_token: 0.000003,
                    completion_token: 0.000015,
                    cache_read_token: 3e-7,
                    cache_write_token: 0.00000375,
                },
            },
        },
        'text-embedding-ada-002': {
            model: 'text-embedding-ada-002',
            cost: {
                default: { prompt_token: 0.0000001, completion_token: 0 },
            },
        },
        'mistral-7b-instruct-v0.2': {
            model: 'mistral-7b-instruct-v0.2',
            cost: {
                default: { prompt_token: 0.0000002, completion_token: 0.0000002 },
                mistral: { prompt_token: 0.0000002, completion_token: 0.0000002 },
            },
        },
        'llama-3-70b-instruct': {
            model: 'llama-3-70b-instruct',
            cost: {
                default: { prompt_token: 0.0000006, completion_token: 0.0000006 },
            },
        },
    }

    return {
        gatewayCostsByModel,
        manualCostsByModel,
    }
})

describe('service tier pricing', () => {
    it('prices a served flex tier from the openai-flex row', () => {
        const result = findCostFromModel('gpt-5-mini', { $ai_provider: 'openai', $ai_service_tier: 'flex' })
        // Silently pricing flex at standard rates overstates every flex call 2x.
        expect(result?.cost.provider).toBe('openai-flex')
        expect(result?.cost.cost.prompt_token).toBe(0.000000125)
        expect(result?.cost.cost.web_search).toBe(0.01)
    })

    it('prices a served priority tier from the openai-fast row', () => {
        const result = findCostFromModel('gpt-5-mini', { $ai_provider: 'openai', $ai_service_tier: 'priority' })
        // Priority is a 2x surcharge; pricing it standard underreports every token cost by half.
        expect(result?.cost.provider).toBe('openai-fast')
        expect(result?.cost.cost.prompt_token).toBe(0.0000005)
    })

    it('prices a served priority tier from the provider-literal key when the book names it so', () => {
        const result = findCostFromModel('gemini-3-flash-preview', {
            $ai_provider: 'gemini',
            $ai_service_tier: 'priority',
        })
        // Tier-key naming is per-provider; probing only "-fast" here fell back to the
        // standard row and underreported by 44%.
        expect(result?.cost.provider).toBe('google-ai-studio-priority')
        expect(result?.cost.cost.prompt_token).toBe(0.0000009)
    })

    it('falls back to the standard row, not default, when the tier key is missing', () => {
        const result = findCostFromModel('gpt-4', { $ai_provider: 'openai', $ai_service_tier: 'flex' })
        // The default key can carry promotional pricing, so a missing tier key must not reach it.
        expect(result?.cost.provider).toBe('openai')
        expect(result?.cost.cost.prompt_token).toBe(0.00003)
    })

    it.each(['auto', 'default', undefined, '__proto__', 'constructor'])('prices tier %p at standard rates', (tier) => {
        const result = findCostFromModel('gpt-5-mini', { $ai_provider: 'openai', $ai_service_tier: tier })
        expect(result?.cost.provider).toBe('openai')
        expect(result?.cost.cost.prompt_token).toBe(0.00000025)
    })

    it('prices an error event by its explicit tier', () => {
        // $ai_service_tier writers assert served values on error events too: a flex stream
        // that dies mid-way was billed at flex for its partial tokens.
        const result = findCostFromModel('gpt-5-mini', {
            $ai_provider: 'openai',
            $ai_is_error: true,
            $ai_service_tier: 'flex',
        })
        expect(result?.cost.provider).toBe('openai-flex')
    })

    it('never prices from model parameters', () => {
        // Released SDKs wrote the requested tier there on successful events; a request can
        // be refused, so that key has no served-side provenance.
        const result = findCostFromModel('gpt-5-mini', {
            $ai_provider: 'openai',
            $ai_model_parameters: { service_tier: 'flex' },
        })
        expect(result?.cost.provider).toBe('openai')
        expect(result?.cost.cost.prompt_token).toBe(0.00000025)
    })
})

describe('findCostFromModel()', () => {
    describe('exact matching', () => {
        it('finds exact match in primary costs with provider', () => {
            const result = findCostFromModel('gpt-4', { $ai_provider: 'openai' })

            expect(result).toBeDefined()
            expect(result!.cost.model).toBe('openai/gpt-4')
            expect(result!.source).toBe(CostModelSource.Gateway)
            expect(result!.cost.cost.prompt_token).toBe(0.00003)
        })

        it('finds exact match in manual costs without provider', () => {
            const result = findCostFromModel('gpt-3.5-turbo', {})

            expect(result).toBeDefined()
            expect(result!.cost.model).toBe('gpt-3.5-turbo')
            expect(result!.source).toBe(CostModelSource.Manual)
            expect(result!.cost.cost.prompt_token).toBe(0.0000005)
        })

        it('finds manual cost when model has provider prefix', () => {
            const result = findCostFromModel('openai/gpt-3.5-turbo', {})

            expect(result).toBeDefined()
            expect(result!.cost.model).toBe('gpt-3.5-turbo')
            expect(result!.source).toBe(CostModelSource.Manual)
            expect(result!.cost.cost.prompt_token).toBe(0.0000005)
        })

        it('finds manual cost with provider prefix and provider property', () => {
            const result = findCostFromModel('anthropic/claude-2', { $ai_provider: 'openrouter' })

            expect(result).toBeDefined()
            expect(result!.cost.model).toBe('claude-2')
            expect(result!.source).toBe(CostModelSource.Manual)
            expect(result!.cost.cost.prompt_token).toBe(0.000008)
        })

        it('is case-insensitive for exact matches', () => {
            const result = findCostFromModel('GPT-4', { $ai_provider: 'openai' })

            expect(result).toBeDefined()
            expect(result!.cost.model).toBe('openai/gpt-4')
            expect(result!.source).toBe(CostModelSource.Gateway)
        })

        it('matches with uppercase provider', () => {
            const result = findCostFromModel('claude-3-5-sonnet', { $ai_provider: 'ANTHROPIC' })

            expect(result).toBeDefined()
            expect(result!.cost.model).toBe('claude-3-5-sonnet')
            expect(result!.source).toBe(CostModelSource.Manual)
        })

        it('prefers manual costs over primary costs when both exist', () => {
            const result = findCostFromModel('claude-3-5-sonnet', { $ai_provider: 'anthropic' })

            expect(result).toBeDefined()
            expect(result!.cost.model).toBe('claude-3-5-sonnet')
            expect(result!.source).toBe(CostModelSource.Manual)
        })
    })

    describe('substring matching - known model in input model', () => {
        it('matches when known model is substring of input (gpt-4 in gpt-4-turbo)', () => {
            const result = findCostFromModel('gpt-4-turbo-2024-04-09', { $ai_provider: 'openai' })

            expect(result).toBeDefined()
            expect(result!.cost.model).toBe('openai/gpt-4')
            expect(result!.source).toBe(CostModelSource.Gateway)
        })

        it('matches longest known model when multiple match', () => {
            const result = findCostFromModel('gpt-4o-mini-2024-07-18', { $ai_provider: 'openai' })

            expect(result).toBeDefined()
            expect(result!.cost.model).toBe('openai/gpt-4o-mini')
            expect(result!.source).toBe(CostModelSource.Gateway)
        })

        it('matches anthropic claude variants when punctuation differs', () => {
            const result = findCostFromModel('claude-3-5-sonnet-20241022', { $ai_provider: 'anthropic' })

            expect(result).toBeDefined()
            expect(result!.cost.model).toBe('anthropic/claude-3.5-sonnet')
            expect(result!.cost.provider).toBe('anthropic')
            expect(result!.source).toBe(CostModelSource.Gateway)
        })

        it('does not match manual costs by substring', () => {
            const result = findCostFromModel('claude-2.1', {})

            expect(result).toBeUndefined()
        })

        it('requires exact manual match when input extends known model name', () => {
            const result = findCostFromModel('mistral-7b-instruct-v0.2-custom', {})

            expect(result).toBeUndefined()
        })
    })

    describe('manual reverse substring matching is disabled', () => {
        it('does not match when input is substring of manual model name', () => {
            const result = findCostFromModel('mistral-7b-instruct', {})

            expect(result).toBeUndefined()
        })

        it('does not match llama variant without exact manual name', () => {
            const result = findCostFromModel('llama-3', {})

            expect(result).toBeUndefined()
        })
    })

    describe('provider filtering', () => {
        it('prefers primary costs when provider matches', () => {
            const result = findCostFromModel('gpt-4', { $ai_provider: 'openai' })

            expect(result).toBeDefined()
            expect(result!.source).toBe(CostModelSource.Gateway)
            expect(result!.cost.provider).toBe('openai')
        })

        it('returns manual costs when provider does not match primary', () => {
            const result = findCostFromModel('gpt-3.5-turbo', { $ai_provider: 'openai' })

            expect(result).toBeDefined()
            expect(result!.source).toBe(CostModelSource.Manual)
        })

        it('uses manual costs when no provider specified', () => {
            const result = findCostFromModel('claude-2', {})

            expect(result).toBeDefined()
            expect(result!.source).toBe(CostModelSource.Manual)
        })

        it('handles unknown provider by returning manual costs', () => {
            const result = findCostFromModel('gpt-3.5-turbo', { $ai_provider: 'custom-provider' })

            expect(result).toBeDefined()
            expect(result!.source).toBe(CostModelSource.Manual)
        })

        it('filters primary costs by provider correctly', () => {
            const resultOpenAI = findCostFromModel('gpt-4', { $ai_provider: 'openai' })
            const resultAnthropic = findCostFromModel('claude-3-5-sonnet', { $ai_provider: 'anthropic' })

            expect(resultOpenAI!.source).toBe(CostModelSource.Gateway)
            expect(resultOpenAI!.cost.model).toBe('openai/gpt-4')
            expect(resultAnthropic!.source).toBe(CostModelSource.Manual)
            expect(resultAnthropic!.cost.provider).toBe('default')
        })
    })

    describe('Bedrock inference profiles', () => {
        test.each([
            ['us', 'bedrock', 'amazon-bedrock-us-east-1'],
            ['us', 'amazon_bedrock', 'amazon-bedrock-us-east-1'],
            ['global', 'bedrock', 'amazon-bedrock-global'],
            ['global', 'amazon_bedrock', 'amazon-bedrock-global'],
        ])('uses the %s profile and %s provider alias to select %s pricing', (profile, provider, expectedProvider) => {
            const result = findCostFromModel(`${profile}.anthropic.claude-bedrock-profile-test`, {
                $ai_provider: provider,
            })

            expect(result).toBeDefined()
            expect(result!.cost.model).toBe('anthropic/claude-bedrock-profile-test')
            expect(result!.cost.provider).toBe(expectedProvider)
        })

        it('keeps an explicit Bedrock provider authoritative over the model profile', () => {
            const result = findCostFromModel('us.anthropic.claude-bedrock-profile-test', {
                $ai_provider: 'amazon-bedrock-global',
            })

            expect(result).toBeDefined()
            expect(result!.cost.provider).toBe('amazon-bedrock-global')
        })

        it('uses the ARN region to select pricing when a US profile spans multiple regions', () => {
            const result = findCostFromModel(
                'arn:aws:bedrock:us-west-2:123456789012:inference-profile/us.anthropic.claude-bedrock-arn-test',
                { $ai_provider: 'bedrock' }
            )

            expect(result).toBeDefined()
            expect(result!.cost.model).toBe('anthropic/claude-bedrock-arn-test')
            expect(result!.cost.provider).toBe('amazon-bedrock-us-west-2')
        })

        test.each(['au', 'unknown'])(
            'preserves generic Bedrock fallback when the %s profile has no catalog provider',
            (profile) => {
                const result = findCostFromModel(`${profile}.anthropic.claude-bedrock-profile-test`, {
                    $ai_provider: 'amazon_bedrock',
                })

                expect(result).toBeDefined()
                expect(result!.cost.provider).toBe('amazon-bedrock-claude-on-aws')
            }
        )

        describe('regional key', () => {
            const regionalCosts = {
                'anthropic/claude-bedrock-regional-test': {
                    model: 'anthropic/claude-bedrock-regional-test',
                    cost: {
                        default: { prompt_token: 0.000001, completion_token: 0.000002 },
                        'amazon-bedrock': { prompt_token: 0.000003, completion_token: 0.000004 },
                        'amazon-bedrock-global': { prompt_token: 0.000003, completion_token: 0.000004 },
                        'amazon-bedrock-regional': { prompt_token: 0.0000033, completion_token: 0.0000044 },
                    },
                },
            }

            test.each([
                ['us.anthropic.claude-bedrock-regional-test', 'amazon-bedrock-regional'],
                ['eu.anthropic.claude-bedrock-regional-test', 'amazon-bedrock-regional'],
                ['anthropic.claude-bedrock-regional-test', 'amazon-bedrock-regional'],
                ['global.anthropic.claude-bedrock-regional-test', 'amazon-bedrock-global'],
                ['claude-bedrock-regional-test', 'amazon-bedrock'],
            ])('prices %s from %s', (model, expectedProvider) => {
                const result = findCostFromModel(model, { $ai_provider: 'bedrock' }, regionalCosts)

                expect(result!.cost.provider).toBe(expectedProvider)
            })

            test.each([
                ['arn:aws:bedrock:us-east-1:123456789012:inference-profile/us.anthropic.claude-bedrock-regional-test'],
                ['US.Anthropic.Claude-Bedrock-Regional-Test'],
                ['bedrock/eu.anthropic.claude-bedrock-regional-test'],
            ])('prices %s from the regional key', (model) => {
                const result = findCostFromModel(model, { $ai_provider: 'bedrock' }, regionalCosts)

                expect(result!.cost.provider).toBe('amazon-bedrock-regional')
            })

            it('keeps a served tier the regional key lacks on the base tier key', () => {
                const costs = {
                    'anthropic/claude-bedrock-regional-test': {
                        model: 'anthropic/claude-bedrock-regional-test',
                        cost: {
                            ...regionalCosts['anthropic/claude-bedrock-regional-test'].cost,
                            'amazon-bedrock-priority': { prompt_token: 0.00000525, completion_token: 0.000007 },
                        },
                    },
                }
                const result = findCostFromModel(
                    'us.anthropic.claude-bedrock-regional-test',
                    { $ai_provider: 'bedrock', $ai_service_tier: 'priority' },
                    costs
                )

                expect(result!.cost.provider).toBe('amazon-bedrock-priority')
            })

            it('keeps a global id off the regional key when the global key is absent', () => {
                const { 'amazon-bedrock-global': _, ...cost } =
                    regionalCosts['anthropic/claude-bedrock-regional-test'].cost
                const costs = {
                    'anthropic/claude-bedrock-regional-test': { model: 'anthropic/claude-bedrock-regional-test', cost },
                }
                const result = findCostFromModel(
                    'global.anthropic.claude-bedrock-regional-test',
                    { $ai_provider: 'bedrock' },
                    costs
                )

                expect(result!.cost.provider).toBe('amazon-bedrock')
            })

            it('ignores a version dot', () => {
                const costs = {
                    'anthropic/claude-regional-4.5': {
                        ...regionalCosts['anthropic/claude-bedrock-regional-test'],
                        model: 'anthropic/claude-regional-4.5',
                    },
                }
                const result = findCostFromModel('claude-regional-4.5', { $ai_provider: 'bedrock' }, costs)

                expect(result!.cost.provider).toBe('amazon-bedrock')
            })
        })

        it('does not infer a Bedrock provider for another provider', () => {
            const result = findCostFromModel('us.anthropic.claude-bedrock-profile-test', {
                $ai_provider: 'anthropic',
            })

            expect(result).toBeDefined()
            expect(result!.cost.provider).toBe('anthropic')
        })
    })

    describe('gateway provider scenarios', () => {
        it('finds manual cost when model has provider prefix, even with gateway provider', () => {
            const result = findCostFromModel('anthropic/claude-3-5-sonnet', { $ai_provider: 'gateway' })

            expect(result).toBeDefined()
            expect(result!.cost.model).toBe('claude-3-5-sonnet')
            expect(result!.cost.provider).toBe('default')
            expect(result!.source).toBe(CostModelSource.Manual)
        })

        it('falls back to OpenRouter when no manual cost exists for prefixed model', () => {
            const result = findCostFromModel('openai/gpt-4', { $ai_provider: 'gateway' })

            expect(result).toBeDefined()
            expect(result!.cost.model).toBe('openai/gpt-4')
            expect(result!.cost.provider).toBe('default')
            expect(result!.source).toBe(CostModelSource.Gateway)
        })

        it('matches model without provider prefix', () => {
            const result = findCostFromModel('claude-3-5-sonnet', { $ai_provider: 'anthropic' })

            expect(result).toBeDefined()
            expect(result!.cost.model).toBe('claude-3-5-sonnet')
            expect(result!.source).toBe(CostModelSource.Manual)
            expect(result!.cost.provider).toBe('default')
        })
    })

    describe('edge cases', () => {
        it('returns undefined for completely unknown model', () => {
            const result = findCostFromModel('completely-unknown-model-xyz-123', { $ai_provider: 'unknown' })

            expect(result).toBeUndefined()
        })

        it('handles empty string model name', () => {
            const result = findCostFromModel('', { $ai_provider: 'openai' })

            expect(result).toBeUndefined()
        })

        it('handles model name with special characters', () => {
            const result = findCostFromModel('gpt-4@latest', { $ai_provider: 'openai' })

            expect(result).toBeDefined()
            expect(result!.cost.model).toBe('openai/gpt-4')
        })

        it('handles model name with slashes', () => {
            const result = findCostFromModel('models/gpt-4', { $ai_provider: 'openai' })

            expect(result).toBeDefined()
            expect(result!.cost.model).toBe('openai/gpt-4')
        })

        it('throws when properties object is undefined', () => {
            expect(() => findCostFromModel('gpt-3.5-turbo', undefined as unknown as Properties)).toThrow(TypeError)
        })

        it('handles properties without provider field', () => {
            const result = findCostFromModel('claude-2', { $ai_model: 'claude-2' })

            expect(result).toBeDefined()
            expect(result!.source).toBe(CostModelSource.Manual)
        })

        it('handles null provider', () => {
            const result = findCostFromModel('gpt-3.5-turbo', { $ai_provider: null as any })

            expect(result).toBeDefined()
            expect(result!.source).toBe(CostModelSource.Manual)
        })
    })

    describe('cost data completeness', () => {
        it('returns model with cache costs when available', () => {
            const result = findCostFromModel('claude-3-5-sonnet', { $ai_provider: 'anthropic' })

            expect(result).toBeDefined()
            expect(result!.source).toBe(CostModelSource.Manual)
            expect(result!.cost.cost.cache_read_token).toBe(3e-7)
            expect(result!.cost.cost.cache_write_token).toBe(0.00000375)
        })

        it('returns model without cache costs for models that do not support it', () => {
            const result = findCostFromModel('gpt-3.5-turbo', {})

            expect(result).toBeDefined()
            expect(result!.cost.cost.cache_read_token).toBeUndefined()
            expect(result!.cost.cost.cache_write_token).toBeUndefined()
        })

        it('returns embedding model with zero completion cost', () => {
            const result = findCostFromModel('text-embedding-ada-002', {})

            expect(result).toBeDefined()
            expect(result!.cost.cost.completion_token).toBe(0)
        })
    })
})

describe('requireSpecialCost()', () => {
    it('returns true for gemini-2.5-pro-preview', () => {
        expect(requireSpecialCost('gemini-2.5-pro-preview')).toBe(true)
    })

    it.each(['gemini-2.5-pro-preview-tts', 'google/gemini-2.5-pro-preview-tts', 'GEMINI-2.5-PRO-PREVIEW-TTS'])(
        'keeps %s out of the text-model context threshold rewrite',
        (model) => {
            expect(requireSpecialCost(model)).toBe(false)
            expect(getNewModelName(model, 200001)).toBe(model)
        }
    )

    it('returns true for gemini-2.5-pro-preview variants', () => {
        expect(requireSpecialCost('gemini-2.5-pro-preview-0514')).toBe(true)
    })

    it('is case-insensitive', () => {
        expect(requireSpecialCost('GEMINI-2.5-PRO-PREVIEW')).toBe(true)
        expect(requireSpecialCost('Gemini-2.5-Pro-Preview')).toBe(true)
    })

    it('returns false for other gemini models', () => {
        expect(requireSpecialCost('gemini-2.0-flash')).toBe(false)
        expect(requireSpecialCost('gemini-1.5-pro')).toBe(false)
    })

    it('returns false for non-gemini models', () => {
        expect(requireSpecialCost('gpt-4')).toBe(false)
        expect(requireSpecialCost('claude-3-5-sonnet')).toBe(false)
    })

    it('returns false for empty string', () => {
        expect(requireSpecialCost('')).toBe(false)
    })
})

describe('getNewModelName()', () => {
    const callGetNewModelName = (properties: Properties) =>
        getNewModelName(properties.$ai_model as string, properties.$ai_input_tokens)

    describe('gemini-2.5-pro-preview threshold logic', () => {
        it('returns standard model name for input tokens <= 200k', () => {
            const properties: Properties = {
                $ai_model: 'gemini-2.5-pro-preview',
                $ai_input_tokens: 200000,
            }

            expect(callGetNewModelName(properties)).toBe('gemini-2.5-pro-preview')
        })

        it('returns large model name for input tokens > 200k', () => {
            const properties: Properties = {
                $ai_model: 'gemini-2.5-pro-preview',
                $ai_input_tokens: 200001,
            }

            expect(callGetNewModelName(properties)).toBe('gemini-2.5-pro-preview:large')
        })

        it('handles significantly large input tokens', () => {
            const properties: Properties = {
                $ai_model: 'gemini-2.5-pro-preview',
                $ai_input_tokens: 1000000,
            }

            expect(callGetNewModelName(properties)).toBe('gemini-2.5-pro-preview:large')
        })

        it('returns standard model when input tokens is undefined', () => {
            const properties: Properties = {
                $ai_model: 'gemini-2.5-pro-preview',
            }

            expect(callGetNewModelName(properties)).toBe('gemini-2.5-pro-preview')
        })

        it('returns standard model when input tokens is 0', () => {
            const properties: Properties = {
                $ai_model: 'gemini-2.5-pro-preview',
                $ai_input_tokens: 0,
            }

            expect(callGetNewModelName(properties)).toBe('gemini-2.5-pro-preview')
        })

        it('is case-insensitive for model name', () => {
            const properties: Properties = {
                $ai_model: 'GEMINI-2.5-PRO-PREVIEW',
                $ai_input_tokens: 250000,
            }

            expect(callGetNewModelName(properties)).toBe('gemini-2.5-pro-preview:large')
        })

        it('works with model variants containing gemini-2.5-pro-preview', () => {
            const properties: Properties = {
                $ai_model: 'google/gemini-2.5-pro-preview-0514',
                $ai_input_tokens: 250000,
            }

            expect(callGetNewModelName(properties)).toBe('gemini-2.5-pro-preview:large')
        })
    })

    describe('non-special models', () => {
        it('returns original model name for gpt-4', () => {
            const properties: Properties = {
                $ai_model: 'gpt-4',
                $ai_input_tokens: 300000,
            }

            expect(callGetNewModelName(properties)).toBe('gpt-4')
        })

        it('returns original model name for claude models', () => {
            const properties: Properties = {
                $ai_model: 'claude-3-5-sonnet',
                $ai_input_tokens: 300000,
            }

            expect(callGetNewModelName(properties)).toBe('claude-3-5-sonnet')
        })

        it('returns original model name for other gemini models', () => {
            const properties: Properties = {
                $ai_model: 'gemini-2.0-flash',
                $ai_input_tokens: 300000,
            }

            expect(callGetNewModelName(properties)).toBe('gemini-2.0-flash')
        })
    })

    describe('edge cases', () => {
        it('handles empty string model', () => {
            const properties: Properties = {
                $ai_model: '',
                $ai_input_tokens: 250000,
            }

            expect(callGetNewModelName(properties)).toBe('')
        })

        it('handles negative input tokens', () => {
            const properties: Properties = {
                $ai_model: 'gemini-2.5-pro-preview',
                $ai_input_tokens: -1000,
            }

            expect(callGetNewModelName(properties)).toBe('gemini-2.5-pro-preview')
        })
    })
})

describe('findCostFromModel() match ties', () => {
    const rate = (prompt: number): { prompt_token: number; completion_token: number } => ({
        prompt_token: prompt,
        completion_token: prompt * 5,
    })
    const row = (model: string, cost: Record<string, ReturnType<typeof rate>>): ModelCostRow => ({
        model,
        cost: { default: rate(9e-6), ...cost } as ModelCostRow['cost'],
    })
    const table = (...rows: ModelCostRow[]): Record<string, ModelCostRow> =>
        Object.fromEntries(rows.map((r) => [r.model.toLowerCase(), r]))
    // Both orders, so a pass never depends on which row the table yields first.
    const bothOrders = (a: ModelCostRow, b: ModelCostRow): Array<Record<string, ModelCostRow>> => [
        table(a, b),
        table(b, a),
    ]

    // A vendor row that sorts before the real one and repeats its name.
    const ai21Sonnet = row('ai21/claude-sonnet-4-5-20250929', { ai21: rate(1e-12) })
    const anthropicSonnet = row('anthropic/claude-sonnet-4-5-20250929', { anthropic: rate(3e-6) })

    it.each(bothOrders(ai21Sonnet, anthropicSonnet))(
        'prices a tie from the row carrying the event provider key',
        (costs) => {
            const result = findCostFromModel('claude-sonnet-4-5-20250929', { $ai_provider: 'anthropic' }, costs)
            expect(result!.cost.model).toBe('anthropic/claude-sonnet-4-5-20250929')
            expect(result!.cost.provider).toBe('anthropic')
            expect(result!.cost.cost.prompt_token).toBe(3e-6)
        }
    )

    it.each(bothOrders(ai21Sonnet, anthropicSonnet))('resolves the event provider through its alias', (costs) => {
        const result = findCostFromModel('claude-sonnet-4-5-20250929', { $ai_provider: 'claude' }, costs)
        expect(result!.cost.model).toBe('anthropic/claude-sonnet-4-5-20250929')
    })

    it.each(bothOrders(ai21Sonnet, anthropicSonnet))(
        'prefers the provider row for a shortened model name too',
        (costs) => {
            const result = findCostFromModel('claude-sonnet-4-5', { $ai_provider: 'anthropic' }, costs)
            expect(result!.cost.model).toBe('anthropic/claude-sonnet-4-5-20250929')
        }
    )

    it.each(bothOrders(row('aaaa/x-model-1', {}), row('z/x-model-1', {})))(
        'breaks a contained-name tie toward the shorter row name and a shortened input by name order',
        (costs) => {
            expect(findCostFromModel('x-model-1-2026', {}, costs)!.cost.model).toBe('z/x-model-1')
            // Step 3 keeps the book's first-in-name-order pick, so only the provider key changes it.
            expect(findCostFromModel('x-model', {}, costs)!.cost.model).toBe('aaaa/x-model-1')
        }
    )

    it.each(bothOrders(row('bb/x-model-1', {}), row('aa/x-model-1', {})))(
        'breaks a tie between equal-length names by name order',
        (costs) => {
            expect(findCostFromModel('x-model-1-2026', { $ai_provider: 'openai' }, costs)!.cost.model).toBe(
                'aa/x-model-1'
            )
            expect(findCostFromModel('x-model', {}, costs)!.cost.model).toBe('aa/x-model-1')
        }
    )

    it.each(bothOrders(ai21Sonnet, anthropicSonnet))(
        'picks the same row for an inherited object key as for no provider',
        (costs) => {
            const inherited = findCostFromModel('claude-sonnet-4-5-20250929', { $ai_provider: 'constructor' }, costs)
            expect(inherited!.cost.model).toBe(findCostFromModel('claude-sonnet-4-5-20250929', {}, costs)!.cost.model)
        }
    )

    const flexSample = row('aa/sample', { 'openai-flex': rate(1e-7) })
    const prioritySample = row('bb/sample', { 'openai-priority': rate(2e-6) })

    it.each(bothOrders(flexSample, prioritySample))('breaks a tie toward the served tier key', (costs) => {
        const priority = findCostFromModel('sample', { $ai_provider: 'openai', $ai_service_tier: 'priority' }, costs)
        expect(priority!.cost.model).toBe('bb/sample')
        expect(priority!.cost.provider).toBe('openai-priority')
        const flex = findCostFromModel('sample', { $ai_provider: 'openai', $ai_service_tier: 'flex' }, costs)
        expect(flex!.cost.model).toBe('aa/sample')
    })

    it('reaches the fuzzy match for a model named after an inherited member', () => {
        const costs = table(row('x/constructor-model', { openai: rate(1e-6) }))
        expect(findCostFromModel('constructor', {}, costs)!.cost.model).toBe('x/constructor-model')
    })

    // `~` sorts first under en-US collation, and a different model carrying the provider key is not a tie.
    it.each(
        bothOrders(
            row('~anthropic/claude-haiku-latest', {}),
            row('anthropic/claude-haiku-4.5', { anthropic: rate(1e-6) })
        )
    )('keeps the book order for a shortened input across different models', (costs) => {
        expect(findCostFromModel('claude-haiku', {}, costs)!.cost.model).toBe('~anthropic/claude-haiku-latest')
        expect(findCostFromModel('claude-haiku', { $ai_provider: 'anthropic' }, costs)!.cost.model).toBe(
            '~anthropic/claude-haiku-latest'
        )
    })

    it.each(bothOrders(row('aa/x-model-1', {}), row('bb/x-model-1', { openai: rate(1e-6) })))(
        'breaks a shortened-input tie toward the provider row only within the same model name',
        (costs) => {
            expect(findCostFromModel('x-model', {}, costs)!.cost.model).toBe('aa/x-model-1')
            expect(findCostFromModel('x-model', { $ai_provider: 'openai' }, costs)!.cost.model).toBe('bb/x-model-1')
        }
    )

    it.each([
        ['a zero-width character', 'aa/x\u200bmodel-1', 'aa/xmodel-1'],
        ['a different case', 'aa/X-model-1', 'aa/x-model-1'],
    ])('orders names that collate equal by code point (%s)', (_label, a, b) => {
        expect(compareModelNames(a, b)).not.toBe(0)
        expect(Math.sign(compareModelNames(a, b))).toBe(-Math.sign(compareModelNames(b, a)))
    })

    // Pricing matches `google-vertex` to `google-vertex-europe` by partial key, so the row carries it.
    it.each(bothOrders(row('a/gem-pro-1', {}), row('google/gem-pro-1', { 'google-vertex-europe': rate(2e-6) })))(
        'counts a regional key pricing would use as carrying the provider',
        (costs) => {
            const result = findCostFromModel('gem-pro-1-2026', { $ai_provider: 'vertex' }, costs)
            expect(result!.cost.model).toBe('google/gem-pro-1')
            expect(result!.cost.provider).toBe('google-vertex-europe')
        }
    )

    it('keeps an exact match over a provider row', () => {
        const costs = table(anthropicSonnet, ai21Sonnet)
        const result = findCostFromModel('ai21/claude-sonnet-4-5-20250929', { $ai_provider: 'anthropic' }, costs)
        expect(result!.cost.model).toBe('ai21/claude-sonnet-4-5-20250929')
    })

    it('keeps the longest contained name over a provider row', () => {
        const costs = table(row('anthropic/claude-sonnet-4', { anthropic: rate(3e-6) }), ai21Sonnet)
        const result = findCostFromModel('claude-sonnet-4-5-20250929-v2', { $ai_provider: 'anthropic' }, costs)
        expect(result!.cost.model).toBe('ai21/claude-sonnet-4-5-20250929')
        expect(result!.cost.provider).toBe('default')
    })

    it('keeps the provider key choice within the matched row', () => {
        const costs = table(row('openai/gpt-x', { openai: rate(1e-6), azure: rate(2e-6) }))
        expect(findCostFromModel('gpt-x', { $ai_provider: 'azure' }, costs)!.cost.cost.prompt_token).toBe(2e-6)
        expect(findCostFromModel('gpt-x', {}, costs)!.cost.provider).toBe('default')
    })
})
