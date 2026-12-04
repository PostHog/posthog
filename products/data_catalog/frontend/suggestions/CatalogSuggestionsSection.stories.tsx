import { MOCK_DEFAULT_USER } from 'lib/api.mock'

import type { Meta, StoryObj } from '@storybook/react'
import { waitFor } from '@testing-library/react'

import { FEATURE_FLAGS } from 'lib/constants'
import { urls } from 'scenes/urls'

import { mswDecorator } from '~/mocks/browser'
import type { Mocks } from '~/mocks/utils'
import { DataModelingSyncInterval } from '~/types'

import type {
    WarehouseSuggestionApi,
    WarehouseSuggestionStatusApi,
} from 'products/warehouse_suggestions/frontend/generated/api.schemas'
import {
    DeprecateAction,
    warehouseSuggestionsLogic,
} from 'products/warehouse_suggestions/frontend/warehouseSuggestionsLogic'

import { userEvent } from 'storybook/test'

import { catalogStoryMocks, grantWarehouseEditorAccess, inMainContent } from '../catalogStoryFixtures'
import { DataCatalogScene } from '../DataCatalogScene'

const ACTIVE_STATUS: WarehouseSuggestionStatusApi = {
    enabled: true,
    eligible: true,
    days_with_data: 30,
    window_days: 30,
    paused_reason: null,
    refreshed_at: '2026-09-15T08:30:00Z',
    waiting: 0,
    can_show_more: false,
}

function suggestion(
    id: string,
    kind: WarehouseSuggestionApi['kind'],
    name: string,
    payload: Partial<WarehouseSuggestionApi['payload']> = {}
): WarehouseSuggestionApi {
    const read = kind !== 'deprecate'
    return {
        id,
        kind,
        subject_kind: kind === 'certify' ? 'table' : 'saved_query',
        subject_id: `subject-${id}`,
        payload: { subject_name: name, ...payload } as WarehouseSuggestionApi['payload'],
        payload_version: 1,
        evidence: {
            human_requests: read ? 214 : 0,
            human_users: read ? 6 : 0,
            human_days: read ? 27 : 0,
            requests_by_surface: read ? { sql_editor: 150, dashboard: 64 } : {},
            days_with_data: 30,
        },
        evidence_window_start: '2026-08-16T00:00:00Z',
        evidence_window_end: '2026-09-15T00:00:00Z',
        last_seen_at: '2026-09-15T08:30:00Z',
        status: 'proposed',
        surfaced_at: '2026-09-15T08:30:00Z',
        reviewed_by: null,
        reviewed_at: null,
        dismissal_reason: null,
        dismissal_note: null,
        created_asset: null,
        asset_outcome: null,
        realized_seconds_saved_per_month: null,
        realized_bytes_saved_per_month: null,
        can_act: true,
        assignee: null,
    }
}

const MIXED_SUGGESTIONS = [
    suggestion('1', 'materialize', 'orders_daily', {
        refresh_interval_seconds: 86400,
        saves_seconds_per_month: 5400,
        saves_bytes_per_month: 3 * 10 ** 12,
        waiting_seconds_saved_per_month: 5400,
        background_seconds_saved_per_month: 0,
        main_saving: 'waiting',
        read_seconds: 12,
        freshness_today_seconds: 3600,
        freshness_after_seconds: 90000,
        live_sources: { names: ['events'], hidden_count: 0 },
        unknown_sources: { names: [], hidden_count: 0 },
        refresh_interval_basis: 'source_sync',
        refresh_mode: 'full',
    }),
    { ...suggestion('2', 'certify', 'stripe_charges'), assignee: MOCK_DEFAULT_USER },
    suggestion('3', 'deprecate', 'old_marketing_rollup', {
        materialized: true,
        refresh_seconds_per_month: 2700,
        refresh_bytes_per_month: 2 * 10 ** 12,
    }),
]

const MATERIALIZE_PAYLOAD = MIXED_SUGGESTIONS[0].payload

const INCREMENTAL_MATERIALIZE = suggestion('m1', 'materialize', 'sessions_by_plan_daily', {
    ...MATERIALIZE_PAYLOAD,
    subject_name: 'sessions_by_plan_daily',
    refresh_mode: 'incremental',
    incremental_key: 'day',
    unique_key: ['day', 'plan'],
    lookback_seconds: 3600,
})

const UNKNOWN_SOURCES_MATERIALIZE = suggestion('m2', 'materialize', 'stripe_invoices_enriched', {
    ...MATERIALIZE_PAYLOAD,
    subject_name: 'stripe_invoices_enriched',
    unknown_sources: { names: [], hidden_count: 1 },
})

const UNMATERIALIZE = suggestion('u1', 'unmaterialize', 'legacy_signup_funnel', {
    refresh_seconds_per_month: 5400,
    refresh_bytes_per_month: 4 * 10 ** 12,
    live_seconds_per_month: 900,
    live_bytes_per_month: 10 ** 12,
    read_seconds: 3.6,
})

const DEPRECATE = MIXED_SUGGESTIONS[2]

const DEPRECATE_PARTIAL_READ_DATA = { ...DEPRECATE, evidence: { ...DEPRECATE.evidence, days_with_data: 12 } }

function suggestionsMocks(results: WarehouseSuggestionApi[], status: WarehouseSuggestionStatusApi): Mocks {
    const catalog = catalogStoryMocks()
    return {
        ...catalog,
        get: {
            ...catalog.get,
            '/api/projects/:team_id/warehouse_suggestions/': { count: results.length, results },
            '/api/projects/:team_id/warehouse_suggestions/status/': status,
            '/api/projects/:team_id/warehouse_saved_queries/:id/': {
                id: 'subject-m1',
                query: { kind: 'HogQLQuery', query: 'SELECT day, plan, count() FROM events GROUP BY day, plan' },
            },
        },
        post: {
            ...catalog.post,
            '/api/projects/:team_id/warehouse_saved_queries/check_incremental/': {
                eligible: true,
                key_candidates: ['day'],
                unique_key_candidates: ['day', 'plan'],
                key_candidate_types: { day: 'date', plan: 'string' },
                blockers: [],
                warnings: [],
            },
        },
    }
}

const meta: Meta<typeof DataCatalogScene> = {
    title: 'Products/Data catalog/Suggestions',
    component: DataCatalogScene,
    beforeEach: grantWarehouseEditorAccess,
    decorators: [mswDecorator({}), inMainContent('w-256')],
    parameters: {
        pageUrl: urls.dataCatalog('suggestions'),
        mockDate: '2026-09-15T10:30:00Z',
        featureFlags: [FEATURE_FLAGS.TODAY_RAIL_NAV, FEATURE_FLAGS.WAREHOUSE_SUGGESTIONS],
        msw: { mocks: suggestionsMocks(MIXED_SUGGESTIONS, ACTIVE_STATUS) },
        testOptions: { snapshotBrowsers: [] },
    },
}
export default meta

type Story = StoryObj<typeof DataCatalogScene>

export const EveryKind: Story = {}

export const AllCaughtUpWithMoreWaiting: Story = {
    parameters: {
        msw: { mocks: suggestionsMocks([], { ...ACTIVE_STATUS, waiting: 4, can_show_more: true }) },
    },
}

export const AllCaughtUp: Story = {
    parameters: {
        msw: { mocks: suggestionsMocks([], ACTIVE_STATUS) },
    },
}

async function waitForElement<T extends Element>(root: ParentNode, selector: string): Promise<T> {
    return await waitFor(() => {
        const element = root.querySelector<T>(selector)
        if (!element) {
            throw new Error(`${selector} not rendered yet`)
        }
        return element
    })
}

export const FilteredByName: Story = {
    play: async ({ canvasElement }) => {
        const search = await waitForElement<HTMLInputElement>(
            canvasElement,
            '[data-attr="data-catalog-suggestions-search"]'
        )
        await userEvent.type(search, 'stripe')
    },
}

export const BulkApproveDialog: Story = {
    play: async ({ canvasElement }) => {
        await waitForElement(canvasElement, '[aria-label^="Select every"]')
        canvasElement
            .querySelectorAll<HTMLElement>('[aria-label^="Select every"]')
            .forEach((checkbox) => checkbox.click())
        const approve = await waitForElement<HTMLElement>(
            canvasElement,
            '[data-attr="data-catalog-suggestions-bulk-accept"]'
        )
        approve.click()
        await waitForElement(document, '[data-attr="warehouse-suggestions-bulk-accept-dialog"]')
    },
}

interface DialogRequest {
    materializeId?: string
    materializeInterval?: DataModelingSyncInterval
    confirmId?: string
    deprecateAction?: DeprecateAction
}

function dialogStory(results: WarehouseSuggestionApi[], request: DialogRequest): Story {
    return {
        parameters: { msw: { mocks: suggestionsMocks(results, ACTIVE_STATUS) } },
        play: async ({ canvasElement }) => {
            await waitForElement(canvasElement, '[aria-label^="Select every"]')
            const logic = warehouseSuggestionsLogic.findMounted({})
            if (!logic) {
                throw new Error('warehouseSuggestionsLogic is not mounted')
            }
            if (request.materializeId) {
                logic.actions.openMaterializeModal(request.materializeId)
                logic.actions.setMaterializeInterval(request.materializeInterval ?? null)
            }
            if (request.confirmId) {
                logic.actions.openAcceptConfirm(request.confirmId)
                logic.actions.setDeprecateAction(request.deprecateAction ?? 'deprecate')
            }
            await waitForElement(document, '[role="dialog"]')
        },
    }
}

export const MaterializeDialogIncrementalProposal: Story = dialogStory([INCREMENTAL_MATERIALIZE], {
    materializeId: 'm1',
    materializeInterval: '24hour',
})

export const MaterializeDialogLongerScheduleUnknownSources: Story = dialogStory([UNKNOWN_SOURCES_MATERIALIZE], {
    materializeId: 'm2',
    materializeInterval: '7day',
})

export const StopMaterializingDialog: Story = dialogStory([UNMATERIALIZE], { confirmId: 'u1' })

export const DeprecateDialog: Story = dialogStory([DEPRECATE], { confirmId: DEPRECATE.id })

export const DeleteDialog: Story = dialogStory([DEPRECATE], { confirmId: DEPRECATE.id, deprecateAction: 'delete' })

export const DeprecateDialogPartialReadData: Story = dialogStory([DEPRECATE_PARTIAL_READ_DATA], {
    confirmId: DEPRECATE.id,
})
