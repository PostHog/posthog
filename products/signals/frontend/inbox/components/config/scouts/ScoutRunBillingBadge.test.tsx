import '@testing-library/jest-dom'

import { cleanup, render, screen } from '@testing-library/react'

import { mockScoutConfigs } from '../../../__mocks__/scoutConfigs'
import { ScoutRunBillingBadge } from './ScoutRunBillingBadge'

describe('ScoutRunBillingBadge', () => {
    const config = mockScoutConfigs[0]

    afterEach(cleanup)

    it.each([
        ['included', true],
        ['billed', false],
    ] as const)('labels a scout whose run billing is %s as no charge: %s', (runBilling, labeled) => {
        render(<ScoutRunBillingBadge config={{ ...config, run_billing: runBilling }} />)
        expect(screen.queryByText('No charge') !== null).toBe(labeled)
    })
})
