import '@testing-library/jest-dom'

import { render, screen } from '@testing-library/react'

import { QuillSurfaceContext } from 'lib/ui/QuillSurface/quillSurfaceContext'

import { PlatformAlertConfigurationApi } from 'products/alerts_platform/frontend/generated/api.schemas'

import { ISSUE_ALERT } from './errorTrackingAlertFixture'
import { ErrorTrackingAlertStatus } from './ErrorTrackingAlertStatus'

describe('Error tracking alert status', () => {
    it.each([
        ['not checked', {}, 'Not checked yet'],
        ['checked without matches', { last_checked_at: '2026-10-05T09:00:00Z' }, 'OK'],
        ['failed before matching a group', { check_status: 'errored' }, 'Errored'],
        ['broken before matching a group', { check_status: 'broken' }, 'Broken'],
        ['paused with a previous failure', { enabled: false, check_status: 'broken' }, 'Disabled'],
    ] satisfies [string, Partial<PlatformAlertConfigurationApi>, string][])(
        'renders %s consistently on both surfaces',
        (_scenario, changes, label) => {
            for (const quill of [false, true]) {
                const { unmount } = render(
                    <QuillSurfaceContext.Provider value={quill}>
                        <ErrorTrackingAlertStatus alert={{ ...ISSUE_ALERT, ...changes }} />
                    </QuillSurfaceContext.Provider>
                )
                expect(screen.getByText(label)).toBeInTheDocument()
                unmount()
            }
        }
    )
})
