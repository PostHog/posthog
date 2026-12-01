import './slack'

import { PropertyOperator } from '~/types'

import { SlackPosterMode, decodeSlackFilters, encodeSlackFilters } from './slackTriggerFilters'
import { getRegisteredTriggerTypes } from './triggerTypeRegistry'

describe('slack message trigger', () => {
    const getTriggerType = (): ReturnType<typeof getRegisteredTriggerTypes>[number] => {
        const triggerType = getRegisteredTriggerTypes().find((t) => t.value === 'slack-message')
        if (!triggerType) {
            throw new Error('Slack message trigger type not registered')
        }
        return triggerType
    }

    describe('filters round-trip', () => {
        it.each<{ name: string; mode: SlackPosterMode; ids: string[] }>([
            { name: 'anyone', mode: 'anyone', ids: [] },
            { name: 'people only', mode: 'people', ids: [] },
            { name: 'apps and bots only', mode: 'apps', ids: [] },
            { name: 'specific people', mode: 'specific_people', ids: ['U01ABCDEF'] },
            { name: 'specific apps', mode: 'specific_apps', ids: ['A01ABCDEF'] },
        ])('survives a save and reload for $name', ({ mode, ids }) => {
            const filters = {
                channels: ['C0ALERTS'],
                posterMode: mode,
                posterIds: ids,
                topLevelOnly: true,
                additional: [],
            }
            expect(decodeSlackFilters(encodeSlackFilters(filters))).toEqual(filters)
        })

        it('keeps filters the native controls do not own', () => {
            const custom = { key: 'text', value: ['fire'], operator: PropertyOperator.IContains, type: 'event' }
            const encoded = encodeSlackFilters({
                channels: ['C0ALERTS'],
                posterMode: 'people',
                posterIds: [],
                topLevelOnly: false,
                additional: [custom],
            })

            expect(encoded).toContainEqual(custom)
            expect(decodeSlackFilters(encoded).additional).toEqual([custom])
        })

        it('reduces picker composites to channel ids', () => {
            const encoded = encodeSlackFilters({
                channels: ['C0ALERTS|#alerts', 'C0INCIDENTS|#incidents'],
                posterMode: 'anyone',
                posterIds: [],
                topLevelOnly: false,
                additional: [],
            })
            expect(decodeSlackFilters(encoded).channels).toEqual(['C0ALERTS', 'C0INCIDENTS'])
        })

        it('separates top-level posts on thread_ts, not the boolean', () => {
            const encoded = encodeSlackFilters({
                channels: [],
                posterMode: 'anyone',
                posterIds: [],
                topLevelOnly: true,
                additional: [],
            })
            expect(encoded).toContainEqual(
                expect.objectContaining({ key: 'thread_ts', operator: PropertyOperator.IsNotSet })
            )
        })

        it.each<SlackPosterMode>(['specific_people', 'specific_apps'])(
            'keeps %s selected before any id is typed',
            (mode) => {
                const encoded = encodeSlackFilters({
                    channels: [],
                    posterMode: mode,
                    posterIds: [],
                    topLevelOnly: false,
                    additional: [],
                })
                expect(decodeSlackFilters(encoded).posterMode).toBe(mode)
            }
        )
    })

    describe('registry entry', () => {
        it.each([
            { name: 'no channel filter', properties: [], valid: false },
            {
                name: 'channel filter present',
                properties: [{ key: 'channel', value: ['C0ALERTS', 'C0INCIDENTS'] }],
                valid: true,
            },
            { name: 'other filters alone', properties: [{ key: 'text', value: ['fire'] }], valid: false },
        ])('validate returns valid=$valid for $name', ({ properties, valid }) => {
            const result = getTriggerType().validate!({
                type: 'internal-event',
                filters: {
                    source: 'internal-events',
                    events: [{ id: '$slack_message_received', type: 'events' }],
                    properties,
                },
            } as any)
            expect(result?.valid).toBe(valid)
        })

        it('validate returns null for a non-Slack internal-event config', () => {
            expect(getTriggerType().validate!({ type: 'event', filters: {} } as any)).toBeNull()
        })

        it('does not claim an internal-event config for a different event', () => {
            expect(getTriggerType().value).not.toBe('internal-event')
            expect(
                getTriggerType().matchConfig!({
                    type: 'internal-event',
                    filters: {
                        source: 'internal-events',
                        events: [{ id: '$activity_log_entry_created', type: 'events' }],
                    },
                } as any)
            ).toBe(false)
        })

        it('buildConfig produces a config recognized by matchConfig', () => {
            const triggerType = getTriggerType()
            const config = triggerType.buildConfig()
            expect(config.type).toBe('internal-event')
            expect(triggerType.matchConfig!(config)).toBe(true)
        })

        it('defaults to people only so a workflow cannot retrigger on its own message', () => {
            expect(decodeSlackFilters(getTriggerType().buildConfig().filters.properties).posterMode).toBe('people')
        })
    })
})
