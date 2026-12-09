import { urls } from 'scenes/urls'

import {
    BillingAlertConfigurationStateEnumApi as PlatformAlertStateApi,
    CalendarUnitEnumApi,
    PlatformAlertApi,
    PlatformAlertConfigurationApi,
} from './generated/api.schemas'
import {
    PlatformAlertConfigurationStatus,
    PlatformAlertListRow,
    PlatformAlertStateCount,
    SOURCE_KINDS,
    configurationListRows,
    configurationStateCounts,
    configurationStatus,
    describeCondition,
    describeGroup,
    describeInterval,
    describeOverflow,
    canChangeFromList,
    canSnoozeGroups,
    groupSnoozeLockedByAlert,
    describeSchedule,
    listRowMute,
    listRowFiringSince,
    groupLabels,
    ruleMetadataEntriesError,
} from './platformAlertFormat'

function makeConfiguration(overrides: Partial<PlatformAlertConfigurationApi> = {}): PlatformAlertConfigurationApi {
    return {
        id: 'configuration-id',
        name: 'Error spike',
        enabled: true,
        labels: {},
        annotations: {},
        created_by: null,
        last_checked_at: null,
        last_error_message: null,
        state_timeline: [],
        destination_types: [],
        managed_via: {},
        source_kind: 'logs',
        alert_kind: 'threshold',
        source_config: {},
        check_interval_minutes: 1,
        recurrence_unit: null,
        anchor_time: null,
        evaluation_periods: 1,
        datapoints_to_alarm: 1,
        cooldown_minutes: 0,
        send_resolved: true,
        schedule_restriction: null,
        next_check_at: null,
        consecutive_failures: 0,
        legacy_configuration_id: null,
        grouping: { mode: 'single', keys: [], max_instances: 100, on_overflow: 'degrade_visible' },
        snooze_until: null,
        check_status: 'ok',
        overflowed_groups: 0,
        overflow_is_lower_bound: false,
        owner: 'source',
        created_at: '2026-10-01T00:00:00Z',
        updated_at: '2026-10-01T00:00:00Z',
        alerts: [],
        ...overrides,
    }
}

function makeAlert(state: PlatformAlertStateApi): PlatformAlertApi {
    return {
        id: `alert-${state}`,
        grouping_key: state,
        state,
        firing_started_at: null,
        last_notified_at: null,
        snooze_until: null,
        labels: {},
    }
}

describe('platformAlertFormat', () => {
    test.each<[string, Partial<PlatformAlertConfigurationApi>, PlatformAlertConfigurationStatus]>([
        ['no groups yet', {}, 'not_checked'],
        [
            'disabled hides group state',
            { enabled: false, alerts: [makeAlert(PlatformAlertStateApi.Firing)] },
            'disabled',
        ],
        [
            'one firing group outranks healthy ones',
            {
                alerts: [
                    makeAlert(PlatformAlertStateApi.NotFiring),
                    makeAlert(PlatformAlertStateApi.Firing),
                    makeAlert(PlatformAlertStateApi.Snoozed),
                ],
            },
            'firing',
        ],
        [
            'broken outranks firing',
            { alerts: [makeAlert(PlatformAlertStateApi.Firing), makeAlert(PlatformAlertStateApi.Broken)] },
            'broken',
        ],
    ])('configurationStatus: %s', (_, overrides, expected) => {
        expect(configurationStatus(makeConfiguration(overrides))).toEqual(expected)
    })

    test('configurationListRows puts the groups of an open alert under it and leaves a closed alert as one row', () => {
        const groups = [makeAlert(PlatformAlertStateApi.Firing), makeAlert(PlatformAlertStateApi.NotFiring)]
        const open = makeConfiguration({ id: 'open', alerts: groups })
        const closed = makeConfiguration({ id: 'closed', alerts: groups })
        expect(configurationListRows([open, closed], ['open'])).toEqual([
            { kind: 'alert', configuration: open },
            { kind: 'group', configuration: open, group: groups[0] },
            { kind: 'group', configuration: open, group: groups[1] },
            { kind: 'alert', configuration: closed },
        ])
    })

    test('configurationListRows keeps an open alert closed once it has one group left, as it has no toggle', () => {
        const single = makeConfiguration({ id: 'single', alerts: [makeAlert(PlatformAlertStateApi.Firing)] })
        expect(configurationListRows([single], ['single'])).toEqual([{ kind: 'alert', configuration: single }])
    })

    test.each<[string, Partial<PlatformAlertApi>, string]>([
        [
            'labels in grouping order',
            { labels: { severity_text: 'error', service_name: 'checkout' } },
            'service_name=checkout severity_text=error',
        ],
        ['no labels falls back to the key', { grouping_key: 'sha256:abc', labels: {} }, 'sha256:abc'],
        ['no key', { grouping_key: '' }, 'Ungrouped'],
    ])('describeGroup: %s', (_, overrides, expected) => {
        const alert = { ...makeAlert(PlatformAlertStateApi.Firing), ...overrides }
        expect(describeGroup(alert, ['service_name', 'severity_text'])).toEqual(expected)
    })

    test.each<[string, string | null, (string | null)[], number | null, ReturnType<typeof listRowMute>]>([
        [
            'alert snooze in the future',
            '2026-10-06T00:00:00Z',
            [null],
            null,
            { kind: 'snoozed', until: '2026-10-06T00:00:00Z' },
        ],
        ['alert snooze in the past', '2026-10-04T00:00:00Z', [null], null, null],
        [
            'two of three groups snoozed',
            null,
            ['2026-10-06T00:00:00Z', null, '2026-10-07T00:00:00Z'],
            null,
            { kind: 'groupsSnoozed', count: 2 },
        ],
        [
            'group row with its own snooze',
            null,
            ['2026-10-06T00:00:00Z'],
            0,
            { kind: 'snoozed', until: '2026-10-06T00:00:00Z' },
        ],
        ['group row with an expired snooze', null, ['2026-10-04T00:00:00Z'], 0, null],
    ])('listRowMute: %s', (_, alertSnooze, groupSnoozes, groupIndex, expected) => {
        const alerts = groupSnoozes.map((snooze_until) => ({
            ...makeAlert(PlatformAlertStateApi.Firing),
            snooze_until,
        }))
        const configuration = makeConfiguration({ snooze_until: alertSnooze, alerts })
        const row: PlatformAlertListRow =
            groupIndex === null
                ? { kind: 'alert', configuration }
                : { kind: 'group', configuration, group: alerts[groupIndex] }
        expect(listRowMute(row, new Date('2026-10-05T12:00:00Z'))).toEqual(expected)
    })

    const firing = (at: string): [PlatformAlertStateApi, string | null] => [PlatformAlertStateApi.Firing, at]
    test.each<[string, boolean, [PlatformAlertStateApi, string | null][], number | null, string | null]>([
        ['an alert with one group', true, [firing('2026-10-05T11:00:00Z')], null, '2026-10-05T11:00:00Z'],
        ['an alert with one group that is not firing', true, [[PlatformAlertStateApi.NotFiring, null]], null, null],
        [
            'an alert with one group that errored while firing',
            true,
            [[PlatformAlertStateApi.Errored, '2026-10-05T11:00:00Z']],
            null,
            null,
        ],
        ['a disabled alert with one group', false, [firing('2026-10-05T11:00:00Z')], null, null],
        [
            'an alert with two groups',
            true,
            [firing('2026-10-05T10:00:00Z'), firing('2026-10-05T11:00:00Z')],
            null,
            null,
        ],
        [
            'a group row',
            true,
            [firing('2026-10-05T10:00:00Z'), firing('2026-10-05T11:00:00Z')],
            1,
            '2026-10-05T11:00:00Z',
        ],
    ])('listRowFiringSince: %s', (_, enabled, groups, groupIndex, expected) => {
        const alerts = groups.map(([state, firing_started_at]) => ({ ...makeAlert(state), firing_started_at }))
        const configuration = makeConfiguration({ enabled, alerts })
        const row: PlatformAlertListRow =
            groupIndex === null
                ? { kind: 'alert', configuration }
                : { kind: 'group', configuration, group: alerts[groupIndex] }
        expect(listRowFiringSince(row)).toEqual(expected)
    })

    test.each<[string, Partial<PlatformAlertConfigurationApi>, boolean]>([
        ['a grouped alert the platform owns', { owner: 'platform' }, true],
        ['a grouped alert its source owns', { owner: 'source' }, false],
        [
            'an ungrouped alert',
            {
                owner: 'platform',
                grouping: { mode: 'single', keys: [], max_instances: 100, on_overflow: 'degrade_visible' },
            },
            false,
        ],
        ['a grouped insight alert the platform owns', { owner: 'platform', source_kind: 'insight' }, false],
        [
            'an alert grouped by all labels',
            {
                owner: 'platform',
                grouping: {
                    mode: 'by_all_result_labels',
                    keys: [],
                    max_instances: 100,
                    on_overflow: 'degrade_visible',
                },
            },
            true,
        ],
    ])('canSnoozeGroups: %s', (_, overrides, expected) => {
        const grouping: PlatformAlertConfigurationApi['grouping'] = {
            mode: 'by_result_labels',
            keys: ['service_name'],
            max_instances: 100,
            on_overflow: 'degrade_visible',
        }
        expect(canSnoozeGroups(makeConfiguration({ grouping, ...overrides }))).toEqual(expected)
    })

    test.each<[string, string | null, boolean]>([
        ['an alert snoozed until later', '2026-10-06T12:00:00Z', true],
        ['an alert whose snooze ended', '2026-10-04T12:00:00Z', false],
        ['an alert with no snooze', null, false],
    ])('groupSnoozeLockedByAlert: %s', (_, snooze_until, expected) => {
        expect(groupSnoozeLockedByAlert(makeConfiguration({ snooze_until }), new Date('2026-10-05T12:00:00Z'))).toEqual(
            expected
        )
    })

    test.each<[string, Partial<PlatformAlertConfigurationApi>, boolean]>([
        ['a platform alert with no source row', { owner: 'platform', legacy_configuration_id: null }, true],
        [
            'a platform alert that keeps its source row',
            { owner: 'platform', legacy_configuration_id: '0192a5b0-0000-7000-8000-000000000001' },
            true,
        ],
        ['a source alert with no source row', { owner: 'source', legacy_configuration_id: null }, false],
        ['a source alert', { owner: 'source', legacy_configuration_id: '0192a5b0-0000-7000-8000-000000000001' }, false],
        ['an insight alert the platform owns', { owner: 'platform', source_kind: 'insight' }, false],
    ])('canChangeFromList: %s', (_, overrides, expected) => {
        expect(canChangeFromList(makeConfiguration(overrides))).toEqual(expected)
    })

    test.each<[string, string | null, string]>([
        [
            'with a source row links to it',
            '0192a5b0-0000-7000-8000-000000000001',
            urls.alert('0192a5b0-0000-7000-8000-000000000001'),
        ],
        ['with no source row links by its own id', null, urls.alert('configuration-id')],
    ])('an insight alert %s', (_, legacyConfigurationId, expected) => {
        const configuration = makeConfiguration({
            source_kind: 'insight',
            legacy_configuration_id: legacyConfigurationId,
        })
        expect(SOURCE_KINDS.insight.alertUrl(configuration)).toEqual(expected)
    })

    test.each<[string, Partial<PlatformAlertConfigurationApi>, PlatformAlertStateCount[]]>([
        ['no groups yet', {}, [{ status: 'not_checked', count: 0 }]],
        [
            'disabled hides group states',
            { enabled: false, alerts: [makeAlert(PlatformAlertStateApi.Firing)] },
            [{ status: 'disabled', count: 1 }],
        ],
        [
            'groups in the same state add up, most urgent state first',
            {
                alerts: [
                    makeAlert(PlatformAlertStateApi.NotFiring),
                    makeAlert(PlatformAlertStateApi.Firing),
                    makeAlert(PlatformAlertStateApi.NotFiring),
                    makeAlert(PlatformAlertStateApi.Errored),
                ],
            },
            [
                { status: 'errored', count: 1 },
                { status: 'firing', count: 1 },
                { status: 'not_firing', count: 2 },
            ],
        ],
    ])('configurationStateCounts: %s', (_, overrides, expected) => {
        expect(configurationStateCounts(makeConfiguration(overrides))).toEqual(expected)
    })

    test.each<[string, Partial<PlatformAlertConfigurationApi>, string]>([
        ['interval', { check_interval_minutes: 15 }, 'Every 15 min'],
        [
            'calendar unit ignores the interval',
            { check_interval_minutes: 15, recurrence_unit: CalendarUnitEnumApi.Week },
            'Every week',
        ],
        [
            'calendar unit with anchor',
            { recurrence_unit: CalendarUnitEnumApi.Day, anchor_time: '09:00' },
            'Every day at 09:00',
        ],
    ])('describeSchedule: %s', (_, overrides, expected) => {
        expect(describeSchedule(makeConfiguration(overrides))).toEqual(expected)
    })

    test.each<[string, Partial<PlatformAlertConfigurationApi>, string]>([
        ['minutes', { check_interval_minutes: 5 }, '5m'],
        ['minutes that are not whole hours stay in minutes', { check_interval_minutes: 90 }, '90m'],
        ['whole hours', { check_interval_minutes: 120 }, '2h'],
        ['whole days', { check_interval_minutes: 1440 }, '1d'],
        [
            'calendar unit ignores the interval',
            { check_interval_minutes: 15, recurrence_unit: CalendarUnitEnumApi.Month },
            '1mo',
        ],
    ])('describeInterval: %s', (_, overrides, expected) => {
        expect(describeInterval(makeConfiguration(overrides))).toEqual(expected)
    })

    test.each<[string, Record<string, unknown>, string]>([
        [
            'logs bound',
            { condition: { threshold_count: 100, threshold_operator: 'below', window_minutes: 5 } },
            'Below 100 in 5 min',
        ],
        [
            'insight bound has no one-line form',
            { condition: { threshold: { bounds: { lower: 10 } }, comparison: { type: 'absolute_value' } } },
            'See source settings',
        ],
        ['no condition', {}, 'See source settings'],
    ])('describeCondition: %s', (_, source_config, expected) => {
        expect(describeCondition(makeConfiguration({ source_config }))).toEqual(expected)
    })

    test.each<[string, number, boolean, string | null]>([
        ['every group fit', 0, false, null],
        ['one group left out', 1, false, 'At its group limit: 1 group not tracked'],
        ['exact count', 3, false, 'At its group limit: 3 groups not tracked'],
        ['results were cut, so the count is a floor', 3, true, 'At its group limit: at least 3 groups not tracked'],
    ])('describeOverflow: %s', (_, overflowed_groups, overflow_is_lower_bound, expected) => {
        expect(describeOverflow(makeConfiguration({ overflowed_groups, overflow_is_lower_bound }))).toEqual(expected)
    })

    test.each<[string, Record<string, string>, string[], string[]]>([
        [
            'follows the alert grouping order and names known columns',
            { severity_text: 'error', service_name: 'checkout' },
            ['service_name', 'severity_text'],
            ['Service: checkout', 'Severity: error'],
        ],
        [
            'keeps an attribute key as written and puts keys outside the grouping last',
            { 'k8s.namespace': 'prod', zone: 'eu', service_name: 'api' },
            ['k8s.namespace', 'service_name'],
            ['k8s.namespace: prod', 'Service: api', 'zone: eu'],
        ],
    ])('groupLabels: %s', (_, labels, keys, expected) => {
        const alert = { ...makeAlert(PlatformAlertStateApi.Firing), labels }
        expect(groupLabels(alert, keys).map(({ name, value }) => `${name}: ${value}`)).toEqual(expected)
    })

    test.each<[string, { name: string; value: string }[], string | undefined]>([
        [
            'accepts distinct names and a blank row',
            [
                { name: 'team', value: 'apm' },
                { name: '', value: '' },
            ],
            undefined,
        ],
        ['refuses a value without a name', [{ name: ' ', value: 'apm' }], 'Give each entry a name'],
        [
            'refuses a repeated name, which would drop one value',
            [
                { name: 'team', value: 'apm' },
                { name: 'team ', value: 'logs' },
            ],
            '"team" is used more than once. Use each name once.',
        ],
    ])('ruleMetadataEntriesError: %s', (_, entries, expected) => {
        expect(ruleMetadataEntriesError(entries)).toEqual(expected)
    })
})
