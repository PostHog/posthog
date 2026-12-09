import '@testing-library/jest-dom'

import { act, cleanup, fireEvent, render, screen } from '@testing-library/react'
import { Provider } from 'kea'
import { toast } from 'react-toastify'

import { FEATURE_FLAGS } from 'lib/constants'
import { lemonToast } from 'lib/lemon-ui/LemonToast'
import { featureFlagLogic } from 'lib/logic/featureFlagLogic'

import { initKeaTests } from '~/test/init'

import { AppToaster } from './AppToaster'

describe('AppToaster', () => {
    beforeEach(() => {
        initKeaTests()
        featureFlagLogic.mount()
        featureFlagLogic.actions.setFeatureFlags([FEATURE_FLAGS.TODAY_RAIL_NAV], {
            [FEATURE_FLAGS.TODAY_RAIL_NAV]: false,
        })
    })

    afterEach(() => {
        act(() => toast.dismiss())
        cleanup()
    })

    // A window blur with no matching focus, such as focus moving into an iframe, must not hold the
    // countdown. The progress bar's CSS animation is the countdown, so its play state shows whether it runs.
    it('keeps a toast counting down after the window loses focus', async () => {
        render(
            <Provider>
                <AppToaster />
            </Provider>
        )
        let id: string | number = ''
        act(() => {
            id = lemonToast.info('Copied token to clipboard')
        })
        await screen.findByText('Copied token to clipboard')
        // jsdom runs no CSS animations, so the enter animation that starts the countdown has to be ended by hand.
        fireEvent.animationEnd(document.getElementById(String(id))!)

        fireEvent.blur(window)

        expect(screen.getByRole('progressbar', { hidden: true })).toHaveStyle({ animationPlayState: 'running' })
    })
})
