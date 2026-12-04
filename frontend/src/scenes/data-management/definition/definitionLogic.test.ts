import { router } from 'kea-router'
import { expectLogic } from 'kea-test-utils'

import { FEATURE_FLAGS } from 'lib/constants'
import { featureFlagLogic } from 'lib/logic/featureFlagLogic'
import {
    createNewDefinition,
    decodeDefinitionId,
    definitionLogic,
} from 'scenes/data-management/definition/definitionLogic'
import { urls } from 'scenes/urls'

import { useMocks } from '~/mocks/jest'
import { initKeaTests } from '~/test/init'
import { mockEventDefinitions, mockEventPropertyDefinition } from '~/test/mocks'

describe('definitionLogic', () => {
    let logic: ReturnType<typeof definitionLogic.build>

    beforeEach(() => {
        useMocks({
            get: {
                '/api/projects/:team/event_definitions/:id': mockEventDefinitions[0],
                '/api/projects/:team/property_definitions/:id': mockEventPropertyDefinition,
            },
        })
        initKeaTests()
    })

    describe('event definition', () => {
        it('load definition on mount', async () => {
            router.actions.push(urls.eventDefinition('1'))
            logic = definitionLogic({ id: '1' })
            logic.mount()
            await expectLogic(logic).toDispatchActions(['loadDefinition', 'loadDefinitionSuccess']).toMatchValues({
                definition: mockEventDefinitions[0],
            })
        })

        it.each([
            ['loads', {}, true],
            ['skips', { [FEATURE_FLAGS.DEFINITION_USAGE_SECTION]: true }, false],
        ])('%s the old query metrics depending on the usage section flag', async (_, flags, expectMetrics) => {
            featureFlagLogic.actions.setFeatureFlags(Object.keys(flags), flags)
            router.actions.push(urls.eventDefinition('1'))
            logic = definitionLogic({ id: '1' })
            logic.mount()
            await expectLogic(logic).toDispatchActions(['loadDefinitionSuccess'])

            expect(logic.values.metricsLoading || logic.values.metrics !== null).toBe(expectMetrics)
        })

        it('reports the loaded event as a Data recent, which stays an event after the page changes', async () => {
            const { id, name } = mockEventDefinitions[0]
            const eventRecent = { type: 'event_definition', name, href: urls.eventDefinition(id) }
            router.actions.push(urls.eventDefinition(id))
            logic = definitionLogic({ id })
            logic.mount()
            await expectLogic(logic).toFinishAllListeners().toMatchValues({ todayRecent: eventRecent })

            router.actions.push(urls.propertyDefinition(id))
            expect(logic.values.todayRecent).toEqual(eventRecent)
        })

        it('load new definition on mount', async () => {
            router.actions.push(urls.eventDefinition('new'))
            logic = definitionLogic({ id: 'new' })
            logic.mount()
            await expectLogic(logic)
                .toDispatchActions(['setDefinition', 'setDefinitionSuccess'])
                .toNotHaveDispatchedActions(['loadDefinition'])
                .toMatchValues({
                    definition: createNewDefinition(true),
                })
        })

        it('stops ingesting the event and returns to the event list', async () => {
            const stopIngesting = jest.fn(() => [200, { ...mockEventDefinitions[0], hidden: true }])
            useMocks({ post: { '/api/projects/:team/event_definitions/:id/stop_ingesting': stopIngesting } })
            router.actions.push(urls.eventDefinition('1'))
            logic = definitionLogic({ id: '1' })
            logic.mount()
            await expectLogic(logic).toDispatchActions(['loadDefinitionSuccess'])

            await expectLogic(logic, () => {
                logic.actions.stopIngestingEvent()
            }).toDispatchActions(['stopIngestingEvent', 'stopIngestingEventSuccess'])

            expect(stopIngesting).toHaveBeenCalledTimes(1)
            expect(router.values.location.pathname).toMatch(new RegExp(`${urls.eventDefinitions()}$`))
        })

        it('stays on the definition when the event filter refuses the condition', async () => {
            useMocks({
                post: {
                    '/api/projects/:team/event_definitions/:id/stop_ingesting': () => [
                        400,
                        {
                            detail: 'The event filter is in dry run. Make it live or remove its conditions, then try again.',
                        },
                    ],
                },
            })
            router.actions.push(urls.eventDefinition('1'))
            logic = definitionLogic({ id: '1' })
            logic.mount()
            await expectLogic(logic).toDispatchActions(['loadDefinitionSuccess'])

            await expectLogic(logic, () => {
                logic.actions.stopIngestingEvent()
            })
                .toDispatchActions(['stopIngestingEvent', 'stopIngestingEventFailure'])
                .toMatchValues({ definition: mockEventDefinitions[0] })

            expect(router.values.location.pathname).toMatch(new RegExp(`${urls.eventDefinition('1')}$`))
        })
    })

    describe('event property definition', () => {
        it('load definition on mount', async () => {
            router.actions.push(urls.propertyDefinition('1'))
            logic = definitionLogic({ id: '1' })
            logic.mount()
            await expectLogic(logic).toDispatchActions(['loadDefinition', 'loadDefinitionSuccess']).toMatchValues({
                definition: mockEventPropertyDefinition,
            })
        })

        it('load new definition on mount', async () => {
            router.actions.push(urls.propertyDefinition('new'))
            logic = definitionLogic({ id: 'new' })
            logic.mount()
            await expectLogic(logic)
                .toDispatchActions(['setDefinition', 'setDefinitionSuccess'])
                .toNotHaveDispatchedActions(['loadDefinition'])
                .toMatchValues({
                    definition: createNewDefinition(false),
                })
        })

        it('decodes route ids without throwing on malformed percent sequences', () => {
            expect(decodeDefinitionId('%24builtin_%24virt_bot_name')).toBe('$builtin_$virt_bot_name')
            expect(decodeDefinitionId('100%off')).toBe('100%off')
            expect(decodeDefinitionId(undefined)).toBeUndefined()
        })

        it('resolves virtual property definitions from the taxonomy instead of the API', async () => {
            router.actions.push(urls.propertyDefinition('$builtin_$virt_bot_name'))
            logic = definitionLogic({ id: '$builtin_$virt_bot_name' })
            logic.mount()
            await expectLogic(logic)
                .toDispatchActions(['loadDefinition', 'loadDefinitionSuccess'])
                .toMatchValues({
                    definition: expect.objectContaining({
                        id: '$builtin_$virt_bot_name',
                        name: '$virt_bot_name',
                        virtual: true,
                    }),
                    definitionMissing: false,
                })
        })
    })
})
