import { fireEvent, render } from '@testing-library/react'
import posthog from 'posthog-js'

import { ImportDashboardDialog } from './ImportDashboardDialog'
import { grafanaClassic } from './service/importDashboard.fixtures'

jest.mock('posthog-js', () => ({ __esModule: true, default: { capture: jest.fn() } }))

function capturedStages(): unknown[] {
    return jest.mocked(posthog.capture).mock.calls.map(([event, properties]) => [event, properties?.import_step])
}

describe('ImportDashboardDialog', () => {
    beforeEach(() => {
        jest.mocked(posthog.capture).mockClear()
    })

    it.each([
        ['a dashboard that converts', JSON.stringify(grafanaClassic), ['opened', 'converted', 'board opened']],
        ['input that is not a dashboard', 'not json', ['opened', 'failed']],
    ])('sends each stage under import_step for %s', (_, input, stages) => {
        render(<ImportDashboardDialog open onClose={() => {}} onOpenBoard={() => {}} />)

        fireEvent.change(document.querySelector('textarea')!, { target: { value: input } })
        fireEvent.click(document.querySelector('[data-attr="dashboard-v2-import-open"]')!)

        expect(capturedStages()).toEqual(stages.map((stage) => ['dashboard v2 import', stage]))
        for (const [, properties] of jest.mocked(posthog.capture).mock.calls) {
            expect(properties).not.toHaveProperty('step')
        }
    })
})
