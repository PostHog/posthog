import { cleanup, render, screen } from '@testing-library/react'
import { useValues } from 'kea'

import { FEATURE_FLAGS } from 'lib/constants'
import { featureFlagLogic } from 'lib/logic/featureFlagLogic'
import { preflightLogic } from 'lib/logic/preflightLogic'
import { sceneLogic } from 'scenes/sceneLogic'
import { Scene } from 'scenes/sceneTypes'
import { userLogic } from 'scenes/userLogic'

import { SupportBookingPopup } from './SupportBookingPopup'

jest.mock('kea', () => ({ ...jest.requireActual('kea'), useValues: jest.fn() }))
jest.mock('./SupportBookingCallout', () => ({
    SupportBookingCallout: ({ onClose }: { onClose: () => void }) => <button onClick={onClose}>Close popup</button>,
}))

describe('SupportBookingPopup', () => {
    let organizationId: string
    let enabled: boolean

    beforeEach(() => {
        localStorage.clear()
        organizationId = 'org-one'
        enabled = false
        jest.mocked(useValues).mockImplementation((logic: any) => {
            if (logic === userLogic) {
                return { user: { organization: { id: organizationId }, team: {} } } as any
            }
            if (logic === preflightLogic) {
                return { isCloudOrDev: true } as any
            }
            if (logic === sceneLogic) {
                return { activeSceneId: Scene.ProjectHomepage } as any
            }
            if (logic === featureFlagLogic) {
                return {
                    receivedFeatureFlags: true,
                    featureFlags: { [FEATURE_FLAGS.ONBOARDING_BOOKING_CALL_POPUP_ENABLED]: enabled },
                } as any
            }
            throw new Error('Unexpected logic')
        })
    })

    afterEach(() => {
        cleanup()
        jest.resetAllMocks()
    })

    it('shows once per organization in this browser after the flag is enabled', () => {
        const { rerender, unmount } = render(<SupportBookingPopup />)
        expect(screen.queryByText('Close popup')).toBeNull()
        expect(localStorage.length).toBe(0)

        enabled = true
        rerender(<SupportBookingPopup />)
        expect(screen.getByText('Close popup')).toBeTruthy()
        unmount()

        const nextVisit = render(<SupportBookingPopup />)
        expect(screen.queryByText('Close popup')).toBeNull()
        organizationId = 'org-two'
        nextVisit.rerender(<SupportBookingPopup />)
        expect(screen.getByText('Close popup')).toBeTruthy()
    })
})
