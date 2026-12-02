import { render } from '@testing-library/react'

import { ActivityChange, ActivityLogItem } from 'lib/components/ActivityLog/humanizeActivity'

import { initKeaTests } from '~/test/init'
import { ActivityScope } from '~/types'

import { dataWarehouseSavedQueryActivityDescriber } from './activityDescriptions'

function describeText(
    changes: ActivityChange[],
    activity: string = 'updated',
    trigger: ActivityLogItem['detail']['trigger'] = null,
    context: ActivityLogItem['detail']['context'] = null
): string {
    const logItem: ActivityLogItem = {
        user: { first_name: 'Max', last_name: 'Hog', email: 'max@posthog.com' },
        activity,
        created_at: '2026-03-01T00:00:00Z',
        scope: ActivityScope.DATA_WAREHOUSE_SAVED_QUERY,
        item_id: '7',
        detail: { name: 'daily view', changes, merge: null, trigger, context },
    }
    const { description } = dataWarehouseSavedQueryActivityDescriber(logItem)
    const { container } = render(<>{description}</>)
    return container.textContent ?? ''
}

const change = (field: string, before: unknown, after: unknown): ActivityChange => ({
    type: ActivityScope.DATA_WAREHOUSE_SAVED_QUERY,
    action: 'changed',
    field,
    before: before as ActivityChange['before'],
    after: after as ActivityChange['after'],
})

describe('dataWarehouseSavedQueryActivityDescriber', () => {
    beforeEach(() => {
        initKeaTests()
    })

    it.each([
        ['column_order', ['id', 'name'], ['name', 'id'], 'reordered 2 columns'],
        ['folder', null, 'folder-1', 'moved the view to the folder-1 folder'],
        ['folder', 'folder-1', null, 'removed the view from its folder'],
        ['is_test', false, true, 'marked the view as a test view'],
        ['is_test', true, false, 'unmarked the view as a test view'],
        ['skip_unchanged_builds', false, true, 'turned on skipping scheduled rebuilds'],
        ['skip_unchanged_builds', true, false, 'turned off skipping scheduled rebuilds'],
        ['new_field', 'before', 'after', 'changed new field'],
    ])('describes %s changes', (field, before, after, expected) => {
        expect(describeText([change(field, before, after)])).toContain(expected)
    })

    it.each([
        [
            null,
            { enabled: true, incremental_key: 'day', unique_key: ['id'], lookback_seconds: 3600 },
            'enabled incremental materialization with incremental key day, unique key id, lookback 1 hour',
        ],
        [{}, { enabled: true, incremental_key: 'day' }, 'enabled incremental materialization'],
        [
            { enabled: true, incremental_key: 'day', unique_key: ['id'], lookback_seconds: 3600 },
            null,
            'disabled incremental materialization',
        ],
        [{ enabled: true, incremental_key: 'day' }, {}, 'disabled incremental materialization'],
        [
            { enabled: true, incremental_key: 'day', unique_key: ['id'] },
            { enabled: false, incremental_key: 'day', unique_key: ['id'] },
            'disabled incremental materialization',
        ],
        [
            { enabled: false, incremental_key: 'day', unique_key: ['id'] },
            { enabled: true, incremental_key: 'day', unique_key: ['id'] },
            'enabled incremental materialization with incremental key day, unique key id',
        ],
        [
            { enabled: true, incremental_key: 'day', lookback_seconds: 3600 },
            { enabled: true, incremental_key: 'hour', lookback_seconds: 7200 },
            'updated incremental materialization settings: incremental key from day to hour, lookback from 1 hour to 2 hours',
        ],
    ])('describes incremental materialization transitions', (before, after, expected) => {
        expect(describeText([change('incremental_config', before, after)])).toContain(expected)
    })

    it.each([
        [{ job_type: 'warehouse_suggestion', job_id: 'suggestion-1', payload: { kind: 'deprecate' } }, true],
        [null, false],
    ])('says when a warehouse suggestion turned materialization off', (trigger, viaSuggestion) => {
        expect(describeText([], 'materialization_disabled', trigger).includes('(via a warehouse suggestion)')).toBe(
            viaSuggestion
        )
    })

    it('says a rename of another view rewrote the query', () => {
        expect(
            describeText(
                [change('query', { query: 'select 1 from stg' }, { query: 'select 1 from staging' })],
                'updated',
                null,
                { renamed_model_id: 'renamed-view-id', old_name: 'stg', new_name: 'staging' }
            )
        ).toBe('Max Hog updated the query on daily view because the view stg was renamed to staging')
    })

    it('attributes a plan floor rewrite to PostHog', () => {
        expect(
            describeText([change('sync_frequency_interval', '0:15:00', '6:00:00')], 'sync_frequency_plan_floor')
        ).toBe(
            "PostHog changed sync frequency from 15 minutes to 6 hours on daily view, the fastest your organization's plan allowed"
        )
    })

    it('keeps the existing activity branches', () => {
        expect(describeText([change('sync_frequency_interval', '0:01:00', '1:00:00')])).toContain(
            'changed sync frequency from 1 minute to 1 hour'
        )
        expect(describeText([change('is_materialized', false, true)])).toContain('enabled materialization')
        expect(describeText([change('query', { query: 'SELECT 1' }, { query: 'SELECT 2' })])).toContain(
            'updated the query'
        )
    })
})
