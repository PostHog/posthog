import '@testing-library/jest-dom'

import { cleanup, render, screen } from '@testing-library/react'

import { initKeaTests } from '~/test/init'

import type { SignalReportCheckApi } from 'products/signals/frontend/generated/api.schemas'

import { buildReportCheckRows } from './reportCheckPresentation'
import { ReportCheckRow } from './ReportCheckRow'

function makeCheck(overrides: Partial<SignalReportCheckApi> = {}): SignalReportCheckApi {
    return {
        id: 'check-1',
        title: 'Checkout errors stay at zero',
        rationale: 'The retry fix should stop the exception.',
        kind: 'agent',
        status: 'passed',
        config: { instructions: 'Re-read the issue.', skill_name: 'signals-scout-error-tracking', probe_hints: [] },
        next_run_at: '2026-09-27T09:00:00Z',
        soak_minutes: 10080,
        run_interval_minutes: null,
        runs_remaining: 0,
        expires_at: '2026-10-27T09:00:00Z',
        last_run_at: '2026-09-27T09:00:00Z',
        last_outcome: 'passed',
        last_outcome_reason: null,
        dispatched_at: null,
        consecutive_errors: 0,
        created_at: '2026-09-20T09:00:00Z',
        updated_at: '2026-09-27T09:00:00Z',
        ...overrides,
    } as SignalReportCheckApi
}

describe('ReportCheckRow', () => {
    beforeEach(() => {
        initKeaTests()
    })

    afterEach(() => {
        cleanup()
    })

    it('renders terminal check explanations via LemonMarkdown with word-wrapping classes', () => {
        const longUrl =
            'https://us.posthog.com/project/2/sql?q=SELECT%20count()%20FROM%20events%20WHERE%20event%3D%27%24exception%27'
        const explanation = `Verified via [US deploy marker](${longUrl}) and ${longUrl}`
        const [row] = buildReportCheckRows([makeCheck()], new Map([['check-1', explanation]]), 'resolved')
        const { container } = render(
            <ReportCheckRow
                row={row}
                reportId="report-1"
                cancelling={false}
                onCancel={() => undefined}
                onSuggestMetric={() => undefined}
            />
        )

        expect(screen.getByText('Sep 27')).toBeInTheDocument()
        const markdown = container.querySelector('.LemonMarkdown')
        expect(markdown).not.toBeNull()
        expect(markdown).toHaveClass('min-w-0', 'break-words', '[overflow-wrap:anywhere]')
        expect(markdown?.textContent).toContain(explanation)
        expect(container.querySelector('.line-clamp-3')).not.toBeNull()
    })
})
