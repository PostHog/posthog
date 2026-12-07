/* oxlint-disable react-hooks/rules-of-hooks -- useMocks is a test helper, not a React hook */
import { waitFor } from '@testing-library/react'

import { FEATURE_FLAGS } from 'lib/constants'
import { featureFlagLogic } from 'lib/logic/featureFlagLogic'

import { useMocks } from '~/mocks/jest'
import { initKeaTests } from '~/test/init'

import { inboxBulkActionsLogic } from '../logics/inboxBulkActionsLogic'
import { inboxFiltersLogic } from '../logics/inboxFiltersLogic'
import { reportListLogic, sectionListLogicProps } from '../logics/reportListLogic'
import { INBOX_REPORT_SECTION_KEYS, INBOX_SCOPE_ENTIRE_PROJECT, SignalReport, SignalReportStatus } from '../types'
import { inboxReportQueue, reportQueuePosition } from './reportQueue'

function makeReport(id: string, isSuggestedReviewer = false): SignalReport {
    return {
        id,
        title: `Report ${id}`,
        summary: 'summary',
        status: SignalReportStatus.READY,
        total_weight: 0,
        signal_count: 1,
        artefact_count: 0,
        is_suggested_reviewer: isSuggestedReviewer,
        priority: 'P2',
        source_products: ['error_tracking'],
        created_at: '2026-06-11T10:00:00Z',
        updated_at: '2026-06-11T10:00:00Z',
    } satisfies SignalReport
}

function planLayer(id: string, leadId: string): SignalReport {
    return {
        ...makeReport(id),
        link_summary: {
            kind: 'part_of',
            report: null,
            plan: {
                id: 'plan',
                title: 'plan',
                steps: ['a', 'b'].map((step) => ({ id: step, title: step, state: 'waiting' as const })),
                lead_step_id: leadId,
            },
            other_links: [],
        },
    }
}

describe('reportQueuePosition', () => {
    test.each([
        ['the first report', 'a', { position: 1, total: 54, previousId: null, nextId: 'b' }],
        ['a middle report', 'b', { position: 2, total: 54, previousId: 'a', nextId: 'c' }],
        ['the last loaded report', 'c', { position: 3, total: 54, previousId: 'b', nextId: null }],
        ['a report that the list does not hold', 'z', null],
    ])('%s', (_name, id, expected) => {
        expect(reportQueuePosition(['a', 'b', 'c'], 54, id)).toEqual(expected)
    })

    it('never counts fewer reports than the list holds', () => {
        expect(reportQueuePosition(['a', 'b', 'c'], 0, 'c')?.total).toBe(3)
    })

    async function mountLists(reports: SignalReport[], flags: Record<string, boolean | string>): Promise<void> {
        useMocks({
            get: {
                '/api/projects/:team_id/signals/reports/available_reviewers': {},
                '/api/projects/:team_id/signals/reports/': { count: reports.length, next: null, results: reports },
            },
        })
        initKeaTests()
        featureFlagLogic.mount()
        featureFlagLogic.actions.setFeatureFlags([], { [FEATURE_FLAGS.TODAY_RAIL_NAV]: true, ...flags })
        inboxFiltersLogic.mount()
        inboxFiltersLogic.actions.setScope(INBOX_SCOPE_ENTIRE_PROJECT)
        const lists = INBOX_REPORT_SECTION_KEYS.map((sectionKey) => reportListLogic(sectionListLogicProps(sectionKey)))
        lists.forEach((list) => {
            list.mount()
            list.actions.ensureLoaded()
        })
        await waitFor(() => expect(lists.every((list) => list.values.isLoaded)).toBe(true))
    }

    test.each([
        ['leads with the For you group in the Quill list', true, { position: 2, previousId: 'b', nextId: 'c' }],
        ['keeps the merged order in the control arm', false, { position: 1, previousId: null, nextId: 'b' }],
    ])('%s', async (_name, quillUi, expected) => {
        await mountLists([makeReport('a'), makeReport('b', true), makeReport('c')], {
            [FEATURE_FLAGS.SELF_DRIVING_QUILL_UI]: quillUi ? 'test' : 'control',
        })

        expect(inboxReportQueue('a')).toMatchObject(expected)
    })

    test.each([
        ['steps over the layers a plan card stands for', [], 'c', { position: 2, previousId: 'b', nextId: null }],
        ['keeps a selected layer on its own card', ['a'], 'a', { position: 1, previousId: null, nextId: 'c' }],
    ])('with plan cards, %s', async (_name, selected, reportId, expected) => {
        await mountLists([planLayer('a', 'b'), planLayer('b', 'b'), makeReport('c')], {
            [FEATURE_FLAGS.SELF_DRIVING_QUILL_UI]: 'test',
            [FEATURE_FLAGS.INBOX_CARDS_LINK_RELATED_REPORTS]: true,
        })
        inboxBulkActionsLogic.mount()
        selected.forEach((id) => inboxBulkActionsLogic.actions.toggleReportSelection(id))

        expect(inboxReportQueue(reportId)).toMatchObject(expected)
    })
})
