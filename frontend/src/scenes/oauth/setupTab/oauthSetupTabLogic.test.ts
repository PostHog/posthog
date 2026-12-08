import { MOCK_TEAM_ID } from 'lib/api.mock'

import { router } from 'kea-router'
import { expectLogic } from 'kea-test-utils'
import posthog from 'posthog-js'

import { lemonToast } from 'lib/lemon-ui/LemonToast'
import { urls } from 'scenes/urls'

import { initKeaTests } from '~/test/init'

import { type PromptCopyState, oauthSetupTabLogic } from './oauthSetupTabLogic'

type SetupTabLogic = ReturnType<typeof oauthSetupTabLogic.build>

function mountSetupTabLogic(): SetupTabLogic {
    const logic = oauthSetupTabLogic({
        placement: 'new_tab',
        appName: 'Example app',
        setupProject: null,
        oauthClientEventProperties: { oauth_client_name: 'Example app', oauth_client_id: 'example-client' },
    })
    logic.mount()
    return logic
}

function stubClipboard(works: boolean): void {
    const writeText = works ? () => Promise.resolve() : () => Promise.reject(new Error('denied'))
    Object.defineProperty(navigator, 'clipboard', { value: { writeText }, configurable: true })
    document.execCommand = () => {
        throw new Error('not allowed')
    }
}

describe('oauthSetupTabLogic', () => {
    const originalClipboard = navigator.clipboard
    const originalExecCommand = document.execCommand
    let captured: [string, Record<string, unknown>?, unknown?][]
    let toasts: [string, unknown][]

    beforeEach(() => {
        initKeaTests()
        router.actions.push(urls.oauthSetupTab())
        captured = []
        jest.spyOn(posthog, 'capture').mockImplementation((...args) => {
            captured.push(args as [string, Record<string, unknown>?, unknown?])
            return undefined
        })
        toasts = []
        const recordToast =
            (kind: string) =>
            (message: unknown): string => {
                toasts.push([kind, message])
                return kind
            }
        jest.spyOn(lemonToast, 'info').mockImplementation(recordToast('info'))
        jest.spyOn(lemonToast, 'success').mockImplementation(recordToast('success'))
        jest.spyOn(lemonToast, 'warning').mockImplementation(recordToast('warning'))
        jest.spyOn(lemonToast, 'error').mockImplementation(recordToast('error'))
    })

    afterEach(() => {
        jest.restoreAllMocks()
        delete (window as any).closed
        Object.defineProperty(navigator, 'clipboard', { value: originalClipboard, configurable: true })
        document.execCommand = originalExecCommand
    })

    it.each([
        { browser: 'closes the tab', tabCloses: true, endsOn: urls.oauthSetupTab() },
        { browser: 'keeps the tab open', tabCloses: false, endsOn: urls.project(MOCK_TEAM_ID) },
    ])('after Done, when the browser $browser, the page ends on $endsOn', async ({ tabCloses, endsOn }) => {
        jest.spyOn(window, 'close').mockImplementation(() => {
            Object.defineProperty(window, 'closed', { value: tabCloses, configurable: true })
        })
        const logic = mountSetupTabLogic()

        await expectLogic(logic, () => logic.actions.finish()).toFinishAllListeners()

        expect(router.values.location.pathname).toBe(endsOn)
        expect(captured.filter(([event]) => event === 'oauth_setup_tab_done')).toEqual([
            [
                'oauth_setup_tab_done',
                expect.objectContaining({ oauth_client_id: 'example-client', placement: 'new_tab' }),
                { transport: 'sendBeacon' },
            ],
        ])
    })

    it.each<{
        way: string
        act: (logic: SetupTabLogic) => void
        clipboardWorks?: boolean
        events: [string, string?][]
        promptCopyState: PromptCopyState | null
    }>([
        {
            way: 'copies the setup prompt',
            act: (logic) => logic.actions.copyPrompt(),
            clipboardWorks: true,
            events: [['oauth_setup_tab_option_clicked', 'hog_setup'], ['oauth_setup_tab_prompt_copied']],
            promptCopyState: 'copied',
        },
        {
            way: 'copies the setup prompt in a browser that blocks the clipboard',
            act: (logic) => logic.actions.copyPrompt(),
            clipboardWorks: false,
            events: [['oauth_setup_tab_option_clicked', 'hog_setup']],
            promptCopyState: 'failed',
        },
        {
            way: 'opens a pull request',
            act: (logic) => logic.actions.openPullRequestFlow(),
            events: [['oauth_setup_tab_option_clicked', 'github']],
            promptCopyState: null,
        },
        {
            way: 'opens the website builder guides',
            act: (logic) => logic.actions.siteBuilderDocsOpened(),
            events: [['oauth_setup_tab_option_clicked', 'no_codebase'], ['oauth_setup_tab_docs_opened']],
            promptCopyState: null,
        },
        {
            way: 'opens and closes the other ways to install',
            act: (logic) => {
                logic.actions.setOtherWaysOpen(true)
                logic.actions.setOtherWaysOpen(false)
            },
            events: [['oauth_setup_tab_other_ways_opened']],
            promptCopyState: null,
        },
    ])(
        'when the person $way, it records the events the experiment reads and shows no toast',
        async ({ act, clipboardWorks, events, promptCopyState }) => {
            stubClipboard(clipboardWorks ?? true)
            const logic = mountSetupTabLogic()

            await expectLogic(logic, () => act(logic)).toFinishAllListeners()

            expect(
                captured
                    .filter(([event]) => event !== 'oauth_setup_tab_shown')
                    .map(([event, properties]) => (properties?.option ? [event, properties.option] : [event]))
            ).toEqual(events)
            expect(logic.values.promptCopyState).toBe(promptCopyState)
            expect(toasts).toEqual([])
        }
    )
})
