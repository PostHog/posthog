import { combineUrl } from 'kea-router'

import { urls } from 'scenes/urls'

import {
    inboxRedirectHashParams,
    inboxReportBackLabel,
    inboxReportDetailUrl,
    inboxTabRedirectPath,
} from './inboxReportUrls'

describe('inbox report urls', () => {
    describe('inboxReportDetailUrl', () => {
        it('links straight to the report from inside the inbox', () => {
            expect(inboxReportDetailUrl('r1')).toBe(urls.inboxReport('reports', 'r1'))
        })

        it('carries the return path for a card embedded outside the inbox', () => {
            expect(inboxReportDetailUrl('r1', '/customers')).toBe(
                `${urls.inboxReport('reports', 'r1')}?back=%2Fcustomers`
            )
        })
    })

    describe('inboxReportBackLabel', () => {
        it.each<[string, string]>([
            [urls.inboxTriage(), 'Triage'],
            [`${urls.inboxTriage()}?report=r1&at=2`, 'Triage'],
            [urls.inbox('monitoring'), 'Monitoring'],
            [urls.inbox('scouts'), 'Scouts'],
            [urls.inboxScout('signals-scout-error-tracking'), 'Scout'],
            [`${urls.inboxScout('signals-scout-error-tracking', 'finding-1')}?tab=runs`, 'Scout'],
            [urls.inboxFindings(), 'Findings'],
            [urls.inboxRuns(), 'Runs'],
            [urls.inboxScratchpad(), 'Scratchpad'],
            [urls.inbox('spaces'), 'Back'],
            ['/inbox/spaces/11111111-1111-4111-8111-111111111111/reports', 'Back'],
            ['/customers', 'Back'],
        ])('labels %s as %s', (backUrl, label) => {
            expect(inboxReportBackLabel(backUrl)).toBe(label)
        })
    })

    // Slack notifications and bookmarks carry whichever tab segments were live when they were
    // written, so old-layout segments redirect to the surface that replaced them.
    describe('inboxTabRedirectPath', () => {
        it.each<[string | undefined, string | null]>([
            // The three old report lists are sections of one list now, so they all land on it.
            ['pulls', urls.inbox('reports')],
            ['archived', urls.inbox('reports')],
            ['not-actionable', urls.inbox('reports')],
            ['runs', urls.inboxRuns()],
            ['config', urls.settings('environment-self-driving')],
            ['settings', urls.settings('environment-self-driving')],
            // Live segments and bare report ids are left for their own route handlers.
            ['reports', null],
            ['scouts', null],
            ['sources', null],
            ['0198a1b2-report-id', null],
            [undefined, null],
        ])('maps %s', (tab, path) => {
            expect(inboxTabRedirectPath(tab)).toBe(path)
        })

        it.each(['config', 'settings'])('sends a scout template link on %s to the Scouts tab', (tab) => {
            expect(inboxTabRedirectPath(tab, {}, { createScout: 'payload' })).toBe(urls.inbox('scouts'))
        })

        it.each(['config', 'settings'])('sends a steering bookmark on %s to the steering setting', (tab) => {
            const { hashParams } = combineUrl(`/inbox/${tab}#steering`)
            const redirectPath = inboxTabRedirectPath(tab, {}, hashParams)
            expect(redirectPath).not.toBeNull()

            const { url } = combineUrl(redirectPath!, {}, inboxRedirectHashParams(redirectPath!, hashParams))

            expect(url).toBe(urls.settings('environment-self-driving', 'self-driving-steering'))
        })
    })
})
