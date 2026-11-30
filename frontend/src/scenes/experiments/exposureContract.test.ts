import { dayjs } from 'lib/dayjs'

import {
    ExperimentEventExposureConfig,
    ExperimentExposureConfig,
    ExperimentExposureCriteria,
    HogQLQueryModifiers,
    NodeKind,
} from '~/queries/schema/schema-general'
import { AnyPropertyFilter, PropertyFilterType, PropertyOperator } from '~/types'

import {
    draftDefaultExposureEvent,
    exposureEventLabel,
    getActivationConfig,
    getExposureEventAndProperty,
    hasNegatedEventFilter,
    isDefaultExposureConfig,
    resolvedExposureEvent,
    ruleExposureCriteriaError,
} from './exposureContract'

describe('exposureContract', () => {
    it('uses the fallback event for a local draft without a server-resolved event', () => {
        expect(resolvedExposureEvent({}, '$experiment_exposure')).toBe('$experiment_exposure')
    })

    it('prefers the server-resolved event over the local draft fallback', () => {
        expect(resolvedExposureEvent({ resolved_exposure_event: '$feature_flag_called' }, '$experiment_exposure')).toBe(
            '$feature_flag_called'
        )
    })

    it.each([
        ['no cutoff', null, '$feature_flag_called'],
        ['a cutoff after now', '2026-09-01T00:00:01+00:00', '$feature_flag_called'],
        ['a cutoff at now', '2026-09-01T00:00:00+00:00', '$experiment_exposure'],
        ['a cutoff before now', '2026-08-01T00:00:00+00:00', '$experiment_exposure'],
    ])('gives a draft launched now with %s the default event the backend resolves', (_name, cutoff, expected) => {
        expect(draftDefaultExposureEvent(cutoff, dayjs('2026-09-01T00:00:00Z'))).toBe(expected)
    })

    it.each([
        ['$experiment_exposure', 'Experiment exposure'],
        ['$feature_flag_called', 'Feature flag is called'],
    ])('labels %s as %s', (event, expectedLabel) => {
        expect(exposureEventLabel(event)).toBe(expectedLabel)
    })

    it.each([
        [
            'stored default config',
            {
                kind: NodeKind.ExperimentEventExposureConfig,
                event: '$feature_flag_called',
                properties: [],
            },
            true,
        ],
        [
            'custom event config',
            { kind: NodeKind.ExperimentEventExposureConfig, event: 'checkout_started', properties: [] },
            false,
        ],
        ['action config', { kind: NodeKind.ActionsNode, id: 42 }, false],
    ])('identifies %s for exposure labels', (_name, exposureConfig, expected) => {
        expect(
            isDefaultExposureConfig(exposureConfig as NonNullable<ExperimentExposureCriteria['exposure_config']>)
        ).toBe(expected)
    })

    // Guards the three-way branch that mirrors the backend `get_exposure_event_and_property`:
    // action configs must yield `event: null` (actions match multiple events) so callers never
    // filter action-based exposures down to a single event name.
    it.each<[string, ExperimentExposureCriteria | undefined, { event: string | null; variantProperty: string }]>([
        ['no exposure config', undefined, { event: '$feature_flag_called', variantProperty: '$feature_flag_response' }],
        [
            'default $feature_flag_called config',
            {
                exposure_config: {
                    kind: NodeKind.ExperimentEventExposureConfig,
                    event: '$feature_flag_called',
                    properties: [],
                },
            },
            { event: '$feature_flag_called', variantProperty: '$feature_flag_response' },
        ],
        [
            'custom event config',
            {
                exposure_config: {
                    kind: NodeKind.ExperimentEventExposureConfig,
                    event: 'checkout_started',
                    properties: [],
                },
            },
            { event: 'checkout_started', variantProperty: '$feature/my-flag' },
        ],
        [
            'action config',
            { exposure_config: { kind: NodeKind.ActionsNode, id: 42 } },
            { event: null, variantProperty: '$feature/my-flag' },
        ],
    ])('resolves the exposure event and variant property for %s', (_name, exposureCriteria, expected) => {
        expect(getExposureEventAndProperty({ featureFlagKey: 'my-flag', exposureCriteria })).toEqual(expected)
    })

    // The cutoff swaps the default event server-side, so the default branches must name the
    // resolved event while a custom event stays untouched.
    it.each<[string, ExperimentExposureCriteria | undefined, string | null]>([
        ['no exposure config', undefined, '$experiment_exposure'],
        [
            'default $feature_flag_called config',
            {
                exposure_config: {
                    kind: NodeKind.ExperimentEventExposureConfig,
                    event: '$feature_flag_called',
                    properties: [],
                },
            },
            '$experiment_exposure',
        ],
        [
            'custom event config',
            {
                exposure_config: {
                    kind: NodeKind.ExperimentEventExposureConfig,
                    event: 'checkout_started',
                    properties: [],
                },
            },
            'checkout_started',
        ],
        ['action config', { exposure_config: { kind: NodeKind.ActionsNode, id: 42 } }, null],
    ])('uses the resolved default event for %s', (_name, exposureCriteria, expectedEvent) => {
        expect(
            getExposureEventAndProperty({
                featureFlagKey: 'my-flag',
                exposureCriteria,
                resolvedExposureEvent: '$experiment_exposure',
            }).event
        ).toBe(expectedEvent)
    })

    // Mirrors the backend `has_activation_config` gate: activation only composes with the
    // default exposure, so a custom exposure_config must disable it.
    const activationConfig: ExperimentEventExposureConfig = {
        kind: NodeKind.ExperimentEventExposureConfig,
        event: 'activated',
        properties: [],
    }
    it.each<[string, ExperimentExposureCriteria | undefined, boolean]>([
        ['no criteria', undefined, false],
        ['activation alone', { activation_config: activationConfig }, true],
        [
            'activation with the stored default exposure config',
            {
                exposure_config: {
                    kind: NodeKind.ExperimentEventExposureConfig,
                    event: '$feature_flag_called',
                    properties: [],
                },
                activation_config: activationConfig,
            },
            true,
        ],
        [
            'activation with a pinned $experiment_exposure config',
            {
                exposure_config: {
                    kind: NodeKind.ExperimentEventExposureConfig,
                    event: '$experiment_exposure',
                    properties: [],
                },
                activation_config: activationConfig,
            },
            true,
        ],
        [
            'activation ignored under a custom exposure config',
            {
                exposure_config: {
                    kind: NodeKind.ExperimentEventExposureConfig,
                    event: 'checkout_started',
                    properties: [],
                },
                activation_config: activationConfig,
            },
            false,
        ],
        [
            'activation ignored under an action exposure config',
            {
                exposure_config: { kind: NodeKind.ActionsNode, id: 42 },
                activation_config: activationConfig,
            },
            false,
        ],
    ])('resolves the activation config for %s', (_name, exposureCriteria, expectActive) => {
        expect(getActivationConfig(exposureCriteria)).toEqual(expectActive ? activationConfig : undefined)
    })

    it.each<[string, ExperimentExposureCriteria | null, unknown]>([
        ['no criteria', null, null],
        ['test account filtering only', { filterTestAccounts: true }, null],
        [
            'the default event with property filters',
            {
                exposure_config: {
                    kind: NodeKind.ExperimentEventExposureConfig,
                    event: '$feature_flag_called',
                    properties: [
                        { type: PropertyFilterType.Event, key: 'plan', operator: PropertyOperator.Exact, value: 'pro' },
                    ],
                },
            },
            null,
        ],
        [
            'the $experiment_exposure event',
            {
                exposure_config: {
                    kind: NodeKind.ExperimentEventExposureConfig,
                    event: '$experiment_exposure',
                    properties: [],
                },
            },
            null,
        ],
        [
            'a custom event',
            { exposure_config: { kind: NodeKind.ExperimentEventExposureConfig, event: '$pageview', properties: [] } },
            expect.stringContaining('custom exposure'),
        ],
        [
            'an action',
            { exposure_config: { kind: NodeKind.ActionsNode, id: 42 } },
            expect.stringContaining('custom exposure'),
        ],
        [
            'a warehouse query',
            {
                exposure_config: {
                    kind: NodeKind.ExperimentWarehouseNativeExposureConfig,
                    connection_id: 'x',
                    query: 'SELECT 1',
                    unit: { unit_type: 'customer', id_namespace: 'billing_customer_id' },
                },
            },
            expect.stringContaining('warehouse query'),
        ],
        ['an activation event', { activation_config: activationConfig }, expect.stringContaining('activation event')],
    ])('checks %s against an experiment on a flag rule', (_name, exposureCriteria, expectedError) => {
        expect(ruleExposureCriteriaError(exposureCriteria)).toEqual(expectedError)
    })

    const eventConfig = (...properties: AnyPropertyFilter[]): ExperimentEventExposureConfig => ({
        kind: NodeKind.ExperimentEventExposureConfig,
        event: '$pageview',
        properties,
    })
    const eventFilter = (key: string, operator: PropertyOperator): AnyPropertyFilter => ({
        type: PropertyFilterType.Event,
        key,
        operator,
        value: 'x',
    })
    const negatedPersonFilter: AnyPropertyFilter = {
        type: PropertyFilterType.Person,
        key: 'email',
        operator: PropertyOperator.NotIContains,
        value: 'x',
    }

    it.each<
        [
            string,
            ExperimentExposureConfig | undefined,
            boolean,
            (number | null)?,
            HogQLQueryModifiers['personsOnEventsMode']?,
        ]
    >([
        ['no config', undefined, false],
        ['no filters', eventConfig(), false],
        ['a negated event filter', eventConfig(eventFilter('$current_url', PropertyOperator.NotIContains)), true],
        ['a negated filter without a value', eventConfig(eventFilter('step', PropertyOperator.IsNotSet)), true],
        ['a filter that selects', eventConfig(eventFilter('$current_url', PropertyOperator.IContains)), false],
        ['a negated filter on the flag key', eventConfig(eventFilter('$feature_flag', PropertyOperator.IsNot)), false],
        [
            'a negated filter on the group a group experiment counts',
            eventConfig(eventFilter('$group_2', PropertyOperator.IsNot)),
            false,
            2,
        ],
        [
            'a negated filter on a group key in a person experiment',
            eventConfig(eventFilter('$group_2', PropertyOperator.IsNot)),
            true,
            null,
        ],
        ['a negated person filter read from the persons table', eventConfig(negatedPersonFilter), false],
        [
            'a negated person filter read from the events',
            eventConfig(negatedPersonFilter),
            true,
            null,
            'person_id_override_properties_on_events',
        ],
        ['a negated person filter in a group experiment', eventConfig(negatedPersonFilter), true, 2],
        [
            'a negated session filter',
            eventConfig({
                type: PropertyFilterType.Session,
                key: '$entry_current_url',
                operator: PropertyOperator.NotIContains,
                value: 'x',
            }),
            true,
        ],
        [
            'an action with a negated event filter',
            {
                kind: NodeKind.ActionsNode,
                id: 1,
                properties: [eventFilter('$current_url', PropertyOperator.IsNot)],
            },
            true,
        ],
        [
            'a warehouse exposure',
            {
                kind: NodeKind.ExperimentWarehouseNativeExposureConfig,
                connection_id: 'x',
                query: 'SELECT 1',
                unit: { unit_type: 'customer', id_namespace: 'billing_customer_id' },
            },
            false,
        ],
    ])(
        'reads whether the config leaves out events for %s',
        (
            _name,
            config,
            expected,
            groupTypeIndex = null,
            personsOnEventsMode = 'person_id_override_properties_joined'
        ) => {
            expect(hasNegatedEventFilter(config, groupTypeIndex, personsOnEventsMode)).toBe(expected)
        }
    )
})
