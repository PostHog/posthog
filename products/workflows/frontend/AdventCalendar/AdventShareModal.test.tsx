import { act, cleanup, render, screen } from '@testing-library/react'

import { userLogic } from 'scenes/userLogic'

import { initKeaTests } from '~/test/init'
import { UserType } from '~/types'

import { adventCalendarLogic } from './adventCalendarLogic'
import { AdventShareModal } from './AdventShareModal'

describe('AdventShareModal', () => {
    const originalClipboard = Object.getOwnPropertyDescriptor(navigator, 'clipboard')
    const originalExecCommand = document.execCommand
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
        jest.useRealTimers()
        window.localStorage.clear()
        document.execCommand = originalExecCommand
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

    const MESSAGE = 'I opened 2 of 24 doors in the PostHog advent calendar. https://app.posthog.com/workflows/advent'

    const renderWithTwoDoorsOpen = (): void => {
        const { ToastContainer } = jest.requireActual('react-toastify')
        unmountLogic()
        jest.useFakeTimers({ now: new Date(2026, 11, 3, 9, 0), advanceTimers: true })
        const uuid = '0190d8a2-1c4e-7b3a-9f21-5a6b7c8d9e01'
        window.localStorage.setItem(
            'workflows-advent-calendar-progress',
            JSON.stringify({ [uuid]: { opened: [1, 2], answers: { 2: 'tim' } } })
        )
        userLogic.mount()
        userLogic.actions.loadUserSuccess({ ...userLogic.values.user, uuid } as UserType)
        unmountLogic = adventCalendarLogic.mount()
        render(
            <>
                <AdventShareModal isOpen onClose={() => {}} />
                <ToastContainer />
            </>
        )
    }

    const clickLinkedIn = async (type: 'click' | 'auxclick', init: MouseEventInit = {}): Promise<MouseEvent> => {
        const event = new MouseEvent(type, { bubbles: true, cancelable: true, ...init })
        await act(async () => {
            document.querySelector('[data-attr="advent-share-linkedin"]')!.dispatchEvent(event)
        })
        return event
    }

    it.each<[string, 'click' | 'auxclick', MouseEventInit]>([
        ['a click', 'click', {}],
        ['a Cmd-click', 'click', { metaKey: true }],
        ['a middle click', 'auxclick', { button: 1 }],
    ])('copies the message X posts and the link when %s opens LinkedIn', async (_, type, init) => {
        renderWithTwoDoorsOpen()

        await clickLinkedIn(type, init)

        expect(clipboard).toBe(MESSAGE)
        expect(`${sharedLink('advent-share-x', 'text')} ${sharedLink('advent-share-x', 'url')}`).toBe(MESSAGE)
        await screen.findByText('Message copied. Paste it into your LinkedIn post.')
    })

    it('opens LinkedIn without claiming a copy when the browser refuses both clipboard routes', async () => {
        Object.defineProperty(navigator, 'clipboard', {
            configurable: true,
            value: { writeText: () => Promise.reject(new Error('denied')) },
        })
        document.execCommand = () => false
        renderWithTwoDoorsOpen()

        const event = await clickLinkedIn('click')

        expect(event.defaultPrevented).toBe(false)
        expect(document.querySelector('[data-attr="advent-share-linkedin"]')?.getAttribute('target')).toBe('_blank')
        expect(sharedLink('advent-share-linkedin', 'url')).toBe('https://app.posthog.com/workflows/advent')
        expect(screen.queryByText('Message copied. Paste it into your LinkedIn post.')).toBeNull()
    })
})
