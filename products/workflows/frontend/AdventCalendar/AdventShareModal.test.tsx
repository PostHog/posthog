import { act, cleanup, render, screen } from '@testing-library/react'

import { initKeaTests } from '~/test/init'

import { adventCalendarLogic } from './adventCalendarLogic'
import { AdventShareModal } from './AdventShareModal'

describe('AdventShareModal', () => {
    const originalClipboard = Object.getOwnPropertyDescriptor(navigator, 'clipboard')
    let clipboard: string | null
    let unmountLogic: () => void

    beforeEach(() => {
        clipboard = null
        Object.defineProperty(navigator, 'clipboard', {
            configurable: true,
            value: {
                writeText: async (text: string) => {
                    clipboard = text
                },
            },
        })
        initKeaTests()
        unmountLogic = adventCalendarLogic.mount()
    })

    afterEach(() => {
        cleanup()
        unmountLogic()
        if (originalClipboard) {
            Object.defineProperty(navigator, 'clipboard', originalClipboard)
        } else {
            delete (navigator as { clipboard?: Clipboard }).clipboard
        }
    })

    const sharedLink = (dataAttr: string, param: string): string | null => {
        const href = document.querySelector(`[data-attr="${dataAttr}"]`)?.getAttribute('href')
        return href ? new URL(href).searchParams.get(param) : null
    }

    it('shares a link that opens the calendar of whoever follows it', async () => {
        render(<AdventShareModal isOpen onClose={() => {}} />)
        await act(async () => screen.getByText('Copy link').click())

        const links = [sharedLink('advent-share-linkedin', 'url'), sharedLink('advent-share-x', 'url'), clipboard]

        for (const link of links) {
            const url = new URL(link ?? '')
            expect({ origin: url.origin, pathname: url.pathname, search: url.search }).toEqual({
                origin: 'https://app.posthog.com',
                pathname: '/workflows/advent',
                search: '',
            })
        }
    })

    const clickLinkedIn = async (): Promise<boolean> => {
        const button = document.querySelector('[data-attr="advent-share-linkedin"]') as HTMLElement
        let opened = false
        await act(async () => {
            opened = button.dispatchEvent(new MouseEvent('click', { bubbles: true, cancelable: true }))
        })
        return opened
    }

    it('copies the message X posts and the link for LinkedIn, which takes only a link', async () => {
        render(<AdventShareModal isOpen onClose={() => {}} />)

        expect(await clickLinkedIn()).toBe(true)
        expect(sharedLink('advent-share-x', 'text')).toMatch(
            /^I opened \d+ of 24 doors in the PostHog advent calendar\.$/
        )
        expect(clipboard).toBe(`${sharedLink('advent-share-x', 'text')} https://app.posthog.com/workflows/advent`)
    })

    it('still opens LinkedIn when the browser refuses the clipboard', async () => {
        Object.defineProperty(navigator, 'clipboard', {
            configurable: true,
            value: { writeText: () => Promise.reject(new Error('denied')) },
        })
        render(<AdventShareModal isOpen onClose={() => {}} />)

        expect(await clickLinkedIn()).toBe(true)
        expect(sharedLink('advent-share-linkedin', 'url')).toBe('https://app.posthog.com/workflows/advent')
    })
})
