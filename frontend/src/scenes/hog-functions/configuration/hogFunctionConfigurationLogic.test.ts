import { MOCK_DEFAULT_TEAM } from 'lib/api.mock'

import { router } from 'kea-router'
import { expectLogic } from 'kea-test-utils'

import { lemonToast } from '@posthog/lemon-ui'

import api from 'lib/api'
import { ApiError } from 'lib/api-error'
import { teamLogic } from 'scenes/teamLogic'
import { urls } from 'scenes/urls'

import { FlagEvaluationsModeEnumApi } from '~/generated/core/api.schemas'
import { performQuery } from '~/queries/query'
import { NodeKind } from '~/queries/schema/schema-general'
import { initKeaTests } from '~/test/init'
import {
    CyclotronJobFilterEvents,
    CyclotronJobInputType,
    CyclotronJobFiltersType,
    FilterLogicalOperator,
    HogFunctionTemplateType,
    HogFunctionType,
    PropertyFilterType,
    PropertyOperator,
} from '~/types'

import { hogFunctionTemplatesRetrieve } from 'products/cdp/frontend/generated/api'

import { FLAG_CALLS_NOT_LOADABLE } from '../filters/flagCallsMatching'
import { performWideEventsQueryInTwoPhases } from '../sampleEventsQuery'
import { hogFunctionConfigurationLogic, sanitizeInputs } from './hogFunctionConfigurationLogic'

jest.mock('lib/api', () => ({
    ...jest.requireActual('lib/api'),
    hogFunctions: {
        get: jest.fn(),
        update: jest.fn(),
        create: jest.fn(),
    },
}))

jest.mock('products/cdp/frontend/generated/api', () => ({
    ...jest.requireActual('products/cdp/frontend/generated/api'),
    hogFunctionTemplatesRetrieve: jest.fn(),
}))

jest.mock('~/queries/query', () => ({
    ...jest.requireActual('~/queries/query'),
    performQuery: jest.fn(),
}))

jest.mock('../sampleEventsQuery', () => ({
    ...jest.requireActual('../sampleEventsQuery'),
    performWideEventsQueryInTwoPhases: jest.fn(),
}))

// the mock api object

const mockApi = api.hogFunctions as jest.Mocked<typeof api.hogFunctions>
// The logic reads the generated template as the handwritten `HogFunctionTemplateType`, so the fixtures use that shape.
const mockGetTemplate = hogFunctionTemplatesRetrieve as unknown as jest.Mock<Promise<HogFunctionTemplateType>>

const HOG_TEMPLATE: HogFunctionTemplateType = {
    free: false,
    status: 'beta',
    id: 'template-webhook',
    type: 'destination',
    name: 'HTTP Webhook',
    description: 'Sends a webhook templated by the incoming event data',
    code: "let res := fetch(inputs.url, {\n  'headers': inputs.headers,\n  'body': inputs.body,\n  'method': inputs.method\n});\n\nif (inputs.debug) {\n  print('Response', res.status, res.body);\n}",
    code_language: 'hog',
    inputs_schema: [
        {
            key: 'url',
            type: 'string',
            label: 'Webhook URL',
            secret: false,
            required: true,
        },
        {
            key: 'method',
            type: 'choice',
            label: 'Method',
            secret: false,
            choices: [
                {
                    label: 'POST',
                    value: 'POST',
                },
                {
                    label: 'PUT',
                    value: 'PUT',
                },
                {
                    label: 'PATCH',
                    value: 'PATCH',
                },
                {
                    label: 'GET',
                    value: 'GET',
                },
                {
                    label: 'DELETE',
                    value: 'DELETE',
                },
            ],
            default: 'POST',
            required: false,
        },
        {
            key: 'body',
            type: 'json',
            label: 'JSON Body',
            default: {
                event: '{event}',
                person: '{person}',
            },
            secret: false,
            required: false,
        },
        {
            key: 'headers',
            type: 'dictionary',
            label: 'Headers',
            secret: false,
            required: false,
        },
        {
            key: 'debug',
            type: 'boolean',
            label: 'Log responses',
            description: 'Logs the response of http calls for debugging.',
            secret: false,
            required: false,
            default: false,
        },
    ],
    filters: null,
    masking: null,
    icon_url: '/static/posthog-icon.svg',
}

const HOG_FUNCTION: HogFunctionType = {
    ...HOG_TEMPLATE,
    hog: HOG_TEMPLATE.code,
    description: typeof HOG_TEMPLATE.description === 'string' ? HOG_TEMPLATE.description : '',
    created_at: '2021-09-29T14:00:00Z',
    created_by: {} as any,
    id: '123-456-789',
    updated_at: '2021-09-29T14:00:00Z',
    enabled: true,
    status: undefined,
}

describe('hogFunctionConfigurationLogic', () => {
    let logic: ReturnType<typeof hogFunctionConfigurationLogic.build>

    describe('template', () => {
        beforeEach(() => {
            initKeaTests()

            mockGetTemplate.mockReturnValue(Promise.resolve(HOG_TEMPLATE))
            mockApi.create.mockReturnValue(Promise.resolve(HOG_FUNCTION))
            mockApi.update.mockReturnValue(Promise.resolve(HOG_FUNCTION))

            logic = hogFunctionConfigurationLogic({
                templateId: 'test',
            })
        })

        it('has expected defaults', async () => {
            logic.mount()
            await expectLogic(logic).toDispatchActions(['loadTemplate', 'loadTemplateSuccess'])

            expect(logic.values.template).toEqual(HOG_TEMPLATE)
            expect(logic.values.configuration).toEqual({
                name: HOG_TEMPLATE.name,
                type: HOG_TEMPLATE.type,
                description: HOG_TEMPLATE.description,
                inputs_schema: HOG_TEMPLATE.inputs_schema,
                filters: null,
                hog: HOG_TEMPLATE.code,
                icon_url: HOG_TEMPLATE.icon_url,
                inputs: {
                    method: { value: 'POST' },
                    body: {
                        value: {
                            event: '{event}',
                            person: '{person}',
                        },
                    },
                    debug: {
                        value: false,
                    },
                },
                enabled: true,
            })
        })

        it('sets rejects submission if missing inputs', async () => {
            logic.mount()
            await expectLogic(logic).toDispatchActions(['loadTemplate', 'loadTemplateSuccess'])

            await expectLogic(logic, () => {
                logic.actions.submitConfiguration()
            }).toDispatchActions(['submitConfigurationFailure'])

            expect(logic.values.configurationErrors).toMatchObject({
                inputs: {
                    url: 'This field is required',
                },
            })
        })

        it('saves if form valid', async () => {
            logic.mount()
            await expectLogic(logic).toDispatchActions(['loadTemplate', 'loadTemplateSuccess'])
            logic.actions.setConfigurationValue('inputs.url', { value: 'https://posthog.com' })

            await expectLogic(logic, () => {
                logic.actions.submitConfiguration()
            }).toDispatchActions(['upsertHogFunction', 'submitConfigurationSuccess'])
        })

        it.each([
            ['accepted', { event: '{event.event}' }],
            ['rejected', { event: '{event}', person: '{person}' }],
        ])('saves a value PostHog AI suggests only when it is %s', async (outcome, expectedBody) => {
            logic.mount()
            await expectLogic(logic).toDispatchActions(['loadTemplate', 'loadTemplateSuccess'])
            const suggestedBody = { value: { event: '{event.event}' } }

            logic.actions.setOldInputs(HOG_TEMPLATE.inputs_schema ?? [])
            logic.actions.setNewInputs(HOG_TEMPLATE.inputs_schema ?? [])
            logic.actions.setNewInputValues({ body: suggestedBody })
            // The JSON editor reports the previewed value back as a change when it renders it.
            logic.actions.changeInput('body', suggestedBody)
            if (outcome === 'accepted') {
                logic.actions.acceptInputsDiff()
            } else {
                logic.actions.clearInputsDiff()
            }

            expect(logic.values.configuration.inputs?.body).toEqual({ value: expectedBody })
            expect(logic.values.newInputValues).toBeNull()
        })

        it('does not save while a PostHog AI suggestion is pending', async () => {
            logic.mount()
            await expectLogic(logic).toDispatchActions(['loadTemplate', 'loadTemplateSuccess'])
            logic.actions.setConfigurationValue('inputs.url', { value: 'https://posthog.com' })
            logic.actions.setOldInputs(HOG_TEMPLATE.inputs_schema ?? [])
            logic.actions.setNewInputs(HOG_TEMPLATE.inputs_schema ?? [])

            await expectLogic(logic, () => {
                logic.actions.submitConfiguration()
            }).toDispatchActions(['submitConfigurationSuccess'])

            expect(mockApi.create).not.toHaveBeenCalled()
        })

        it('keeps a pending suggested value when the schema is edited during the suggestion', async () => {
            logic.mount()
            await expectLogic(logic).toDispatchActions(['loadTemplate', 'loadTemplateSuccess'])
            const suggestedBody = { value: { event: '{event.event}' } }

            logic.actions.setOldInputs(HOG_TEMPLATE.inputs_schema ?? [])
            logic.actions.setNewInputs(HOG_TEMPLATE.inputs_schema ?? [])
            logic.actions.setNewInputValues({ body: suggestedBody })
            logic.actions.changeInputsSchema(HOG_TEMPLATE.inputs_schema ?? [])

            expect(logic.values.configuration.inputs?.body).toEqual(suggestedBody)
            expect(logic.values.newInputValues).toBeNull()
        })
    })

    describe('sanitizeInputs', () => {
        it('does not send a placeholder value for an untouched secret', () => {
            // A value here can be encrypted over the stored secret, so an untouched secret must
            // carry only { secret: true }.
            const result = sanitizeInputs({
                inputs_schema: [{ key: 'api_key', label: 'API key', type: 'string', secret: true }],
                inputs: { api_key: { value: '********', secret: true } },
            })

            expect(result.api_key.value).toBeUndefined()
            expect(result.api_key.secret).toBe(true)
        })
    })

    describe('log transformation', () => {
        const LOG_TEMPLATE: HogFunctionTemplateType = {
            free: true,
            status: 'stable',
            id: 'template-log-transformation-default',
            type: 'transformation_log',
            name: 'Custom log transformation',
            description: 'Start from scratch.',
            code: 'return record',
            code_language: 'hog',
            inputs_schema: [],
            filters: null,
            masking: null,
            icon_url: '/static/hedgehog/builder-hog-01.png',
        }

        beforeEach(() => {
            initKeaTests()
            mockGetTemplate.mockReturnValue(Promise.resolve(LOG_TEMPLATE))
            logic = hogFunctionConfigurationLogic({ templateId: 'test' })
            logic.mount()
        })

        it('seeds the inline tester with a sample record, not an event', async () => {
            await expectLogic(logic).toDispatchActions(['loadTemplate', 'loadTemplateSuccess'])
            const globals = logic.values.exampleInvocationGlobals
            expect(globals.record).toBeTruthy()
            expect(globals.record?.body).toContain('GET /api/users')
            expect(globals.event).toBeUndefined()
        })

        it('surfaces validation errors on `type` as a toast, since no form field renders them', async () => {
            // The feature-flag gate and the enabled-function cap both reject with attr `type`;
            // without the toast the Save button fails with no visible feedback at all.
            const toastSpy = jest.spyOn(lemonToast, 'error').mockImplementation(() => 'id')
            const detail = 'Log transformations are not enabled for this team.'
            mockApi.create.mockRejectedValue({
                status: 400,
                data: { type: 'validation_error', code: 'invalid_input', attr: 'type', detail },
            })
            await expectLogic(logic).toDispatchActions(['loadTemplate', 'loadTemplateSuccess'])

            await expectLogic(logic, () => {
                logic.actions.submitConfiguration()
            }).toDispatchActions(['upsertHogFunctionFailure'])

            expect(toastSpy).toHaveBeenCalledWith(detail)
        })
    })

    describe('resetting to template', () => {
        const USER_FILTERS: CyclotronJobFiltersType = {
            events: [{ id: '$pageview', name: '$pageview', type: 'events', order: 0 }],
            filter_test_accounts: false,
        }
        const TEMPLATE_DEFAULT_FILTERS: CyclotronJobFiltersType = {
            events: [],
            actions: [],
            filter_test_accounts: true,
        }
        const TEMPLATE_WITH_DEFAULT_FILTERS: HogFunctionTemplateType = {
            ...HOG_TEMPLATE,
            code: `${HOG_TEMPLATE.code}\n// updated`,
            filters: TEMPLATE_DEFAULT_FILTERS,
        }

        beforeEach(() => {
            initKeaTests()
            mockGetTemplate.mockResolvedValue(TEMPLATE_WITH_DEFAULT_FILTERS)
        })

        it.each([
            ['keeps the configured filters over the template defaults', USER_FILTERS, USER_FILTERS],
            ['falls back to the template defaults when none are configured', null, TEMPLATE_DEFAULT_FILTERS],
        ])('%s', async (_name, functionFilters, expectedFilters) => {
            mockApi.get.mockResolvedValue({
                ...HOG_FUNCTION,
                filters: functionFilters,
                template: TEMPLATE_WITH_DEFAULT_FILTERS,
            })
            logic = hogFunctionConfigurationLogic({ id: HOG_FUNCTION.id })
            logic.mount()
            await expectLogic(logic).toDispatchActions(['loadHogFunctionSuccess'])

            await expectLogic(logic, () => {
                logic.actions.resetToTemplate()
            }).toDispatchActions(['setConfigurationValues'])

            expect(logic.values.configuration.filters).toEqual(expectedFilters)
            expect(logic.values.configuration.hog).toEqual(TEMPLATE_WITH_DEFAULT_FILTERS.code)
        })
    })

    describe('duplicating a function', () => {
        const TEMPLATE_WITH_SECRETS: HogFunctionTemplateType = {
            ...HOG_TEMPLATE,
            inputs_schema: [
                ...(HOG_TEMPLATE.inputs_schema ?? []),
                { key: 'api_key', type: 'string', label: 'API key', secret: true, required: false },
                { key: 'secret_headers', type: 'dictionary', label: 'Secret headers', secret: true, required: false },
            ],
        }

        beforeEach(() => {
            initKeaTests()
            mockGetTemplate.mockResolvedValue(TEMPLATE_WITH_SECRETS)
            mockApi.create.mockResolvedValue(HOG_FUNCTION)
        })

        afterEach(() => {
            jest.restoreAllMocks()
        })

        const MASKED_HEADERS = { secret_headers: { secret: true, value: { Authorization: '********' } } }
        const NOTHING_KEPT = { api_key: undefined, secret_headers: undefined, headers: undefined }

        it.each<
            [
                string,
                Record<string, CyclotronJobInputType>,
                CyclotronJobInputType | null,
                Record<string, unknown>,
                boolean,
            ]
        >([
            ['drops a masked string secret', { api_key: { value: undefined, secret: true } }, null, NOTHING_KEPT, true],
            ['drops a dictionary secret with masked entries', MASKED_HEADERS, null, NOTHING_KEPT, true],
            [
                'drops a secret dictionary the user typed a new row into',
                MASKED_HEADERS,
                { secret: false, value: { Authorization: '********', 'x-new': 'typed' } },
                NOTHING_KEPT,
                true,
            ],
            [
                'drops a secret the user typed and did not save',
                { api_key: { value: 'typed-key' } },
                null,
                NOTHING_KEPT,
                true,
            ],
            [
                'keeps the copy enabled when a secret was never set',
                { api_key: { value: '' } },
                null,
                NOTHING_KEPT,
                false,
            ],
            [
                'drops an edited secret dictionary that has only masked rows left',
                MASKED_HEADERS,
                { secret: false, value: { Authorization: '********' } },
                NOTHING_KEPT,
                true,
            ],
            [
                'keeps a plain header whose value looks like a mask',
                { headers: { value: { 'x-literal': '********' } } },
                null,
                { ...NOTHING_KEPT, headers: { 'x-literal': '********' } },
                false,
            ],
        ])('%s', async (_name, sourceInputs, editedSecretHeaders, expectedKept, dropsSecrets) => {
            mockApi.get.mockResolvedValue({
                ...HOG_FUNCTION,
                inputs_schema: TEMPLATE_WITH_SECRETS.inputs_schema,
                inputs: { url: { value: 'https://example.com' }, ...sourceInputs },
                template: TEMPLATE_WITH_SECRETS,
            })
            logic = hogFunctionConfigurationLogic({ id: HOG_FUNCTION.id })
            logic.mount()
            await expectLogic(logic).toDispatchActions(['loadHogFunctionSuccess'])
            if (editedSecretHeaders) {
                logic.actions.setConfigurationValue('inputs.secret_headers', editedSecretHeaders)
                jest.spyOn(window, 'confirm').mockReturnValue(true)
            }
            const toast = jest.spyOn(lemonToast, 'info')
            logic.actions.duplicate()
            expect(toast).toHaveBeenCalledTimes(dropsSecrets ? 1 : 0)

            const copyLogic = hogFunctionConfigurationLogic({ templateId: TEMPLATE_WITH_SECRETS.id })
            copyLogic.mount()
            await expectLogic(copyLogic).toDispatchActions(['loadTemplateSuccess'])
            await expectLogic(copyLogic, () => {
                copyLogic.actions.submitConfiguration()
            }).toDispatchActions(['submitConfigurationSuccess'])

            const sent = mockApi.create.mock.calls[0][0]
            expect(sent.enabled).toEqual(!dropsSecrets)
            const sentInputs = sent.inputs ?? {}
            expect(Object.entries(sentInputs).filter(([, input]) => input?.secret)).toEqual([])
            expect({
                api_key: sentInputs.api_key?.value,
                secret_headers: sentInputs.secret_headers?.value,
                headers: sentInputs.headers?.value,
            }).toEqual(expectedKept)
            expect(sentInputs.url).toMatchObject({ value: 'https://example.com' })
        })

        it('starts the copy disabled when only a mapping loses its secret', async () => {
            mockApi.get.mockResolvedValue({
                ...HOG_FUNCTION,
                inputs: { url: { value: 'https://example.com' } },
                mappings: [
                    {
                        name: 'Mapping with a secret',
                        inputs_schema: [
                            { key: 'token', type: 'string', label: 'Token', secret: true, required: false },
                            { key: 'channel', type: 'string', label: 'Channel', required: false },
                        ],
                        inputs: { token: { value: undefined, secret: true }, channel: { value: 'alerts' } },
                    },
                ],
                template: TEMPLATE_WITH_SECRETS,
            })
            logic = hogFunctionConfigurationLogic({ id: HOG_FUNCTION.id })
            logic.mount()
            await expectLogic(logic).toDispatchActions(['loadHogFunctionSuccess'])
            const toast = jest.spyOn(lemonToast, 'info')
            logic.actions.duplicate()
            expect(toast).toHaveBeenCalledTimes(1)

            const copyLogic = hogFunctionConfigurationLogic({ templateId: TEMPLATE_WITH_SECRETS.id })
            copyLogic.mount()
            await expectLogic(copyLogic).toDispatchActions(['loadTemplateSuccess'])
            await expectLogic(copyLogic, () => {
                copyLogic.actions.submitConfiguration()
            }).toDispatchActions(['submitConfigurationSuccess'])

            const sent = mockApi.create.mock.calls[0][0]
            expect(sent.enabled).toEqual(false)
            const mappingInputs = sent.mappings?.[0].inputs ?? {}
            expect(Object.entries(mappingInputs).filter(([, input]) => input?.secret)).toEqual([])
            expect(mappingInputs.token?.value).toBeUndefined()
            expect(mappingInputs.channel).toMatchObject({ value: 'alerts' })
        })

        it('keeps the user on their edited function without a toast when they cancel leaving it', async () => {
            mockApi.get.mockResolvedValue({
                ...HOG_FUNCTION,
                inputs_schema: TEMPLATE_WITH_SECRETS.inputs_schema,
                inputs: { api_key: { value: undefined, secret: true } },
                template: TEMPLATE_WITH_SECRETS,
            })
            logic = hogFunctionConfigurationLogic({ id: HOG_FUNCTION.id })
            logic.mount()
            await expectLogic(logic).toDispatchActions(['loadHogFunctionSuccess'])
            logic.actions.setConfigurationValue('name', 'Edited name')
            jest.spyOn(window, 'confirm').mockReturnValue(false)
            const toast = jest.spyOn(lemonToast, 'info')
            const { pathname } = router.values.location

            logic.actions.duplicate()

            expect(router.values.location.pathname).toEqual(pathname)
            expect(toast).not.toHaveBeenCalled()
        })
    })

    describe('mapping preview filters', () => {
        beforeEach(() => {
            initKeaTests()
        })

        it('combines mapping matchers with global properties and ignores unsupported global matchers', async () => {
            const globalFilters: CyclotronJobFiltersType = {
                events: [{ id: '$pageview', name: '$pageview', type: 'events' }],
                actions: [{ id: '99', name: 'Globally configured action', type: 'actions' }],
                properties: [{ type: PropertyFilterType.HogQL, key: "properties.plan = 'paid'" }],
            }
            mockGetTemplate.mockResolvedValue({
                ...HOG_TEMPLATE,
                filters: globalFilters,
                mapping_templates: [
                    {
                        name: 'Purchase',
                        include_by_default: true,
                        filters: { actions: [{ id: '42', name: 'Purchased', type: 'actions' }] },
                    },
                    {
                        name: 'Signup',
                        include_by_default: true,
                        filters: { events: [{ id: 'signed up', name: 'signed up', type: 'events' }] },
                    },
                ],
            })
            logic = hogFunctionConfigurationLogic({ templateId: 'test' })
            logic.mount()
            await expectLogic(logic).toDispatchActions(['loadTemplateSuccess'])

            expect(logic.values.matchingFilters).toEqual({
                type: FilterLogicalOperator.And,
                values: [
                    {
                        type: FilterLogicalOperator.Or,
                        values: [
                            {
                                type: FilterLogicalOperator.And,
                                values: [{ type: PropertyFilterType.HogQL, key: "event = 'signed up'" }],
                            },
                            {
                                type: FilterLogicalOperator.And,
                                values: [{ type: PropertyFilterType.HogQL, key: 'matchesAction(42)' }],
                            },
                        ],
                    },
                    {
                        type: FilterLogicalOperator.And,
                        values: [{ type: PropertyFilterType.HogQL, key: "properties.plan = 'paid'" }],
                    },
                ],
            })
            expect(logic.values.configuration.filters).toEqual(globalFilters)
        })

        it('matches every event for an all-events mapping', async () => {
            mockGetTemplate.mockResolvedValue({
                ...HOG_TEMPLATE,
                mapping_templates: [
                    {
                        name: 'All events',
                        include_by_default: true,
                        use_all_events_by_default: true,
                    },
                ],
            })
            logic = hogFunctionConfigurationLogic({ templateId: 'all-events' })
            logic.mount()
            await expectLogic(logic).toDispatchActions(['loadTemplateSuccess'])

            expect(logic.values.matchingFilters).toEqual({
                type: FilterLogicalOperator.And,
                values: [
                    {
                        type: FilterLogicalOperator.Or,
                        values: [
                            {
                                type: FilterLogicalOperator.And,
                                values: [{ type: PropertyFilterType.HogQL, key: 'true' }],
                            },
                        ],
                    },
                ],
            })
        })

        it('matches every event when a mapping has no event or action matchers', async () => {
            mockGetTemplate.mockResolvedValue({
                ...HOG_TEMPLATE,
                mapping_templates: [
                    {
                        name: 'Mapping with removed matchers',
                        include_by_default: true,
                        filters: {},
                    },
                ],
            })
            logic = hogFunctionConfigurationLogic({ templateId: 'removed-matchers' })
            logic.mount()
            await expectLogic(logic).toDispatchActions(['loadTemplateSuccess'])

            expect(logic.values.matchingFilters).toEqual({
                type: FilterLogicalOperator.And,
                values: [
                    {
                        type: FilterLogicalOperator.Or,
                        values: [
                            {
                                type: FilterLogicalOperator.And,
                                values: [{ type: PropertyFilterType.HogQL, key: 'true' }],
                            },
                        ],
                    },
                ],
            })
        })

        it('matches every event across mixed mappings while preserving global properties', async () => {
            const globalProperties: NonNullable<CyclotronJobFiltersType['properties']> = [
                { type: PropertyFilterType.HogQL, key: "properties.plan = 'paid'" },
            ]
            mockGetTemplate.mockResolvedValue({
                ...HOG_TEMPLATE,
                filters: { properties: globalProperties },
                mapping_templates: [
                    {
                        name: 'Signup',
                        include_by_default: true,
                        filters: { events: [{ id: 'signed up', name: 'signed up', type: 'events' }] },
                    },
                    {
                        name: 'All events',
                        include_by_default: true,
                        use_all_events_by_default: true,
                    },
                ],
            })
            logic = hogFunctionConfigurationLogic({ templateId: 'mixed-mappings' })
            logic.mount()
            await expectLogic(logic).toDispatchActions(['loadTemplateSuccess'])

            expect(logic.values.matchingFilters).toEqual({
                type: FilterLogicalOperator.And,
                values: [
                    {
                        type: FilterLogicalOperator.Or,
                        values: [
                            {
                                type: FilterLogicalOperator.And,
                                values: [{ type: PropertyFilterType.HogQL, key: 'true' }],
                            },
                        ],
                    },
                    {
                        type: FilterLogicalOperator.And,
                        values: globalProperties,
                    },
                ],
            })
            expect(logic.values.baseEventsQuery?.fixedProperties).toEqual([logic.values.matchingFilters])
        })
    })

    describe('prefilling a new destination from a configuration link', () => {
        const PAGE_VIEWED_SCHEMA = [{ key: 'eventType', type: 'string' as const, label: 'Event type', required: true }]
        const SIGNED_UP_SCHEMA = [
            ...PAGE_VIEWED_SCHEMA,
            { key: 'signupSource', type: 'string' as const, label: 'Source', required: false },
            { key: 'eventId', type: 'string' as const, label: 'Event ID', required: true, default: '{event.uuid}' },
        ]

        beforeEach(() => {
            initKeaTests()
            mockApi.create.mockResolvedValue(HOG_FUNCTION)
            mockGetTemplate.mockResolvedValue({
                ...HOG_TEMPLATE,
                mapping_templates: [
                    { name: 'Page Viewed', include_by_default: true, inputs_schema: PAGE_VIEWED_SCHEMA },
                    { name: 'Signed Up', include_by_default: true, inputs_schema: SIGNED_UP_SCHEMA },
                ],
            })
        })

        it.each([
            {
                case: 'the template mapping with the same name',
                linkMappings: [{ name: 'signed up', inputs: { eventType: { value: 'SignUp' } } }],
                expectedSchemas: [SIGNED_UP_SCHEMA],
                expectedInputs: [{ eventType: { value: 'SignUp' }, eventId: { value: '{event.uuid}' } }],
            },
            {
                case: 'the default mapping at the same position',
                linkMappings: [
                    { name: 'Trial started', inputs: { eventType: { value: 'Lead' } } },
                    { name: 'Checkout', inputs: { eventType: { value: 'Purchase' } } },
                ],
                expectedSchemas: [PAGE_VIEWED_SCHEMA, SIGNED_UP_SCHEMA],
                expectedInputs: [
                    { eventType: { value: 'Lead' } },
                    { eventType: { value: 'Purchase' }, eventId: { value: '{event.uuid}' } },
                ],
            },
            {
                case: 'a template mapping that has every link input when the one at the same position does not',
                linkMappings: [
                    {
                        name: 'Newsletter',
                        inputs: { signupSource: { value: 'Footer' }, eventId: { value: '{event.properties.id}' } },
                    },
                ],
                expectedSchemas: [SIGNED_UP_SCHEMA],
                expectedInputs: [{ signupSource: { value: 'Footer' }, eventId: { value: '{event.properties.id}' } }],
            },
            {
                case: 'no schema when no template mapping has every link input',
                linkMappings: [{ name: 'Refund', inputs: { orderId: { value: '1' } } }],
                expectedSchemas: [undefined],
                expectedInputs: [{}],
            },
        ])(
            'gives a link mapping without an inputs_schema $case',
            async ({ linkMappings, expectedSchemas, expectedInputs }) => {
                router.actions.push(urls.hogFunctionNew('template-webhook'), undefined, {
                    configuration: { inputs: { url: { value: 'https://example.com/hook' } }, mappings: linkMappings },
                })
                logic = hogFunctionConfigurationLogic({ templateId: 'template-webhook' })
                logic.mount()
                await expectLogic(logic).toDispatchActions(['loadTemplateSuccess'])

                await expectLogic(logic, () => {
                    logic.actions.submitConfiguration()
                }).toDispatchActions(['submitConfigurationSuccess'])

                const savedMappings = mockApi.create.mock.calls[0][0].mappings
                expect(savedMappings?.map((mapping) => mapping.inputs_schema)).toEqual(expectedSchemas)
                expect(savedMappings?.map((mapping) => mapping.inputs)).toMatchObject(expectedInputs)
            }
        )
    })

    describe('loading a missing function or template', () => {
        beforeEach(() => {
            initKeaTests()
        })

        it.each([
            { case: 'function', props: { id: 'missing-id' }, mockFn: mockApi.get, loader: 'loadHogFunction' },
            {
                case: 'template',
                props: { templateId: 'template-missing' },
                mockFn: mockGetTemplate,
                loader: 'loadTemplate',
            },
        ] as const)(
            'resolves a missing $case to null on a 404 so the not-found state renders without filing an exception',
            async ({ props, mockFn, loader }) => {
                // A cross-project deep link or a bad template id 404s here; the loader must swallow it rather
                // than reject, which would surface as an unhandled rejection in error tracking.
                mockFn.mockRejectedValue(new ApiError('Not found', 404))
                logic = hogFunctionConfigurationLogic(props)
                logic.mount()

                await expectLogic(logic).toDispatchActions([loader, `${loader}Success`])
                expect(logic.values.hogFunction).toBeNull()
                expect(logic.values.template).toBeNull()
                expect(logic.values.loaded).toBe(false)
            }
        )

        it.each([
            { case: 'function', props: { id: 'boom-id' }, mockFn: mockApi.get, loader: 'loadHogFunction' },
            {
                case: 'template',
                props: { templateId: 'template-boom' },
                mockFn: mockGetTemplate,
                loader: 'loadTemplate',
            },
        ] as const)('still rejects a $case load on non-404 errors', async ({ props, mockFn, loader }) => {
            mockFn.mockRejectedValue(new ApiError('Boom', 500))
            logic = hogFunctionConfigurationLogic(props)
            logic.mount()

            await expectLogic(logic).toDispatchActions([loader, `${loader}Failure`])
        })
    })

    describe('internal destination without a trigger', () => {
        const INTERNAL_DESTINATION: HogFunctionType = {
            ...HOG_FUNCTION,
            type: 'internal_destination',
            filters: {},
        }

        beforeEach(() => {
            initKeaTests()
            mockApi.get.mockReturnValue(Promise.resolve(INTERNAL_DESTINATION))
            mockApi.update.mockReturnValue(Promise.resolve(INTERNAL_DESTINATION))
            logic = hogFunctionConfigurationLogic({ id: INTERNAL_DESTINATION.id })
            logic.mount()
        })

        it('blocks the save client-side, since the backend requires an explicit event', async () => {
            // A legacy internal destination stores no events at all, so the rule has to catch an
            // absent list and not just an empty one — otherwise the form posts a payload the
            // backend rejects, and the user gets no feedback.
            await expectLogic(logic).toDispatchActions(['loadHogFunction', 'loadHogFunctionSuccess'])

            await expectLogic(logic, () => {
                logic.actions.submitConfiguration()
            }).toDispatchActions(['submitConfigurationFailure'])

            expect(logic.values.configurationErrors.filters).toBe('You must choose a filter')
            expect(mockApi.update).not.toHaveBeenCalled()
        })
    })

    describe('a destination on feature flag calls', () => {
        const FLAG_CALLED: CyclotronJobFilterEvents = {
            id: '$feature_flag_called',
            name: '$feature_flag_called',
            type: 'events',
            order: 0,
            properties: [
                {
                    key: '$feature_flag',
                    value: 'my-flag',
                    operator: PropertyOperator.Exact,
                    type: PropertyFilterType.Event,
                },
            ],
        }
        const PAGEVIEW: CyclotronJobFilterEvents = { id: '$pageview', name: '$pageview', type: 'events', order: 1 }
        const NO_MATCH_IN_30_DAYS =
            'No events match these filters in the last 30 days. Showing an example $pageview event instead.'

        function mountOnMode(
            mode: FlagEvaluationsModeEnumApi,
            events: CyclotronJobFilterEvents[] = [FLAG_CALLED]
        ): void {
            mockGetTemplate.mockReturnValue(Promise.resolve({ ...HOG_TEMPLATE, filters: { events } }))
            teamLogic.actions.loadCurrentTeamSuccess({
                ...MOCK_DEFAULT_TEAM,
                flag_evaluations_mode: mode,
                flag_calls_only_in_flag_evaluations: mode === FlagEvaluationsModeEnumApi.Number2,
            })
            logic = hogFunctionConfigurationLogic({ templateId: 'test' })
            logic.mount()
        }

        beforeEach(() => {
            initKeaTests()
            ;(performQuery as jest.Mock).mockReset()
            ;(performQuery as jest.Mock).mockImplementation(async (query) =>
                query.kind === NodeKind.EventsQuery
                    ? {
                          results: [
                              ['2026-10-16', 700],
                              ['2026-10-17', 3],
                          ],
                      }
                    : {
                          results: [
                              {
                                  data: [0, 500, 0],
                                  count: 500,
                                  labels: ['15-Oct-2026', '16-Oct-2026', '17-Oct-2026'],
                                  days: ['2026-10-15', '2026-10-16', '2026-10-17'],
                              },
                          ],
                      }
            )
            ;(performWideEventsQueryInTwoPhases as jest.Mock).mockReset()
            ;(performWideEventsQueryInTwoPhases as jest.Mock).mockResolvedValue({ results: [] })
        })

        // Mode 1 still writes flag calls to events, so only mode 2 adds the flag_evaluations count.
        it.each([
            ['events', FlagEvaluationsModeEnumApi.Number0, 500, [0, 0, 0], undefined],
            ['read flag evaluations', FlagEvaluationsModeEnumApi.Number1, 500, [0, 0, 0], undefined],
            [
                'flag evaluations only',
                FlagEvaluationsModeEnumApi.Number2,
                1203,
                [0, 200, 0],
                'person_id_no_override_properties_on_events',
            ],
        ])(
            'estimates the calls it would receive on the %s mode',
            async (_name, mode, count, highVolume, flagCallsPersonsMode) => {
                mountOnMode(mode)
                await expectLogic(logic).toDispatchActions(['loadTemplateSuccess', 'sparklineQueryChangedSuccess'])

                expect(logic.values.sparkline?.count).toEqual(count)
                expect(logic.values.sparkline?.data.find(({ name }) => name === 'High volume')?.values).toEqual(
                    highVolume
                )
                const flagCallsQuery = (performQuery as jest.Mock).mock.calls
                    .map(([query]) => query)
                    .find((query) => query.kind === NodeKind.EventsQuery)
                expect(flagCallsQuery?.modifiers?.personsOnEventsMode).toBe(flagCallsPersonsMode)
            }
        )

        it.each([
            [
                'events mode',
                FlagEvaluationsModeEnumApi.Number0,
                [FLAG_CALLED],
                NO_MATCH_IN_30_DAYS,
                '$pageview',
                undefined,
            ],
            // The example flag call names the flag that the destination filters on, so a test run passes the filters.
            [
                'flag evaluations only mode',
                FlagEvaluationsModeEnumApi.Number2,
                [FLAG_CALLED],
                `${FLAG_CALLS_NOT_LOADABLE} Showing an example $feature_flag_called event instead.`,
                '$feature_flag_called',
                'my-flag',
            ],
            // A pageview can still match, so the notice about flag calls does not apply.
            [
                'flag evaluations only mode with a pageview matcher',
                FlagEvaluationsModeEnumApi.Number2,
                [FLAG_CALLED, PAGEVIEW],
                NO_MATCH_IN_30_DAYS,
                '$pageview',
                undefined,
            ],
        ])('explains a missing test event on the %s', async (_name, mode, events, message, exampleEvent, flagKey) => {
            mountOnMode(mode, events)
            await expectLogic(logic).toDispatchActions(['loadTemplateSuccess'])

            await expectLogic(logic, () => {
                logic.actions.loadSampleGlobals()
            }).toDispatchActions(['loadSampleGlobalsSuccess'])

            expect(logic.values.sampleGlobalsError).toEqual(message)
            expect(logic.values.sampleGlobals?.event.event).toEqual(exampleEvent)
            expect(logic.values.sampleGlobals?.event.properties.$feature_flag).toEqual(flagKey)
        })
    })
})
