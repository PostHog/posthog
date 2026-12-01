import '@testing-library/jest-dom'

import { cleanup, fireEvent, render, screen } from '@testing-library/react'
import { Provider } from 'kea'
import posthog from 'posthog-js'

import { initKeaTests } from '~/test/init'

import { NAV_PANEL_PLACEMENT } from './navPanelAdShared'
import { NavPanelBroadcastAd } from './NavPanelBroadcastAd'

const BROADCAST = {
    broadcast: 'test-broadcast',
    title: 'Something new',
    text: 'Read about it.',
    ctas: [{ text: 'Read the docs', href: 'https://example.com/docs' }],
}

describe('NavPanelBroadcastAd', () => {
    afterEach(() => {
        cleanup()
        jest.restoreAllMocks()
    })

    // A Cmd or Ctrl click opens the link in a new tab but never reaches the link's onClick.
    it.each([
        ['a plain click', (link: HTMLElement) => fireEvent.click(link)],
        ['a Cmd click', (link: HTMLElement) => fireEvent.click(link, { metaKey: true })],
        [
            'a middle click',
            (link: HTMLElement) => fireEvent(link, new MouseEvent('auxclick', { bubbles: true, button: 1 })),
        ],
    ])('records %s on a button', (_, click) => {
        const capture = jest.spyOn(posthog, 'capture').mockImplementation(() => undefined)
        initKeaTests()

        render(
            <Provider>
                <NavPanelBroadcastAd broadcast={BROADCAST} placement={NAV_PANEL_PLACEMENT.SIDEBAR} />
            </Provider>
        )
        click(screen.getByText('Read the docs').closest('a') as HTMLElement)

        expect(capture).toHaveBeenCalledWith(
            'nav panel broadcast cta clicked',
            expect.objectContaining({ broadcast: 'test-broadcast', cta_index: 0, cta_href: 'https://example.com/docs' })
        )
    })
})
