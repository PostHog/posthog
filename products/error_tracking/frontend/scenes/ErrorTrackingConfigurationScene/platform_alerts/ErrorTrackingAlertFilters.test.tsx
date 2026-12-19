import '@testing-library/jest-dom'

import { fireEvent, render, screen, within } from '@testing-library/react'

import { useMocks } from '~/mocks/jest'
import { initKeaTests } from '~/test/init'

import { ErrorTrackingAlertFilters } from './ErrorTrackingAlertFilters'

jest.mock('lib/components/AutoSizer', () => ({
    AutoSizer: ({ renderProp }: { renderProp: (size: { height: number; width: number }) => React.ReactNode }) =>
        renderProp({ height: 400, width: 400 }),
}))

describe('Error tracking alert filters', () => {
    it('offers only supported issue properties in the real picker', async () => {
        useMocks({ get: { '/api/projects/:team_id/integrations/': { results: [] } } })
        initKeaTests()
        render(<ErrorTrackingAlertFilters projectId="2" alert={null} />)

        fireEvent.click(within(screen.getByLabelText('Issue filters')).getByText('Add filter'))

        expect(await screen.findByText('Issue severity')).toBeInTheDocument()
        for (const label of ['Issue name', 'Issue assignee', 'Issue first seen']) {
            expect(screen.getAllByText(label).length).toBeGreaterThan(0)
        }
        expect(screen.queryByText('Issue description')).not.toBeInTheDocument()
    })
})
