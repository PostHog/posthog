import { cleanup, render, screen, waitFor } from '@testing-library/react'
import userEvent from '@testing-library/user-event'

import { initKeaTests } from '~/test/init'

import { aeoEnginesLastRun, aeoEnginesList } from '../generated/api'
import { ContentAutopilotDataFreshness } from './ContentAutopilotDataFreshness'

jest.mock('../generated/api', () => ({
    aeoEnginesList: jest.fn(),
    aeoEnginesLastRun: jest.fn(),
}))

describe('ContentAutopilotDataFreshness', () => {
    beforeEach(() => {
        initKeaTests()
        jest.mocked(aeoEnginesList).mockResolvedValue([
            { engine: 'claude-web-search', mode: 'web_search', available: true, enabled: true, frequency: 'weekly' },
        ])
        jest.mocked(aeoEnginesLastRun).mockRejectedValue(new Error('no run yet'))
    })

    afterEach(() => {
        cleanup()
    })

    it('shows the engine schedules to a keyboard user who tabs to the clock', async () => {
        render(<ContentAutopilotDataFreshness />)
        const trigger = await screen.findByLabelText('Engine schedules')

        await userEvent.tab()

        expect(document.activeElement).toBe(trigger)
        await waitFor(() => expect(screen.getByText('Claude')).toBeTruthy())
    })
})
