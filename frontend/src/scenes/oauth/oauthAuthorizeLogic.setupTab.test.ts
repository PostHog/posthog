import { MOCK_DEFAULT_USER, MOCK_ORGANIZATION_ID, MOCK_TEAM_ID } from 'lib/api.mock'

import { expectLogic } from 'kea-test-utils'
import posthog from 'posthog-js'

import { dayjs } from 'lib/dayjs'
import { lemonToast } from 'lib/lemon-ui/LemonToast/LemonToast'
import { userLogic } from 'scenes/userLogic'

import { useMocks } from '~/mocks/jest'
import type { MockSignature } from '~/mocks/utils'
import { initKeaTests } from '~/test/init'
import type { AppContext, OAuthSetupTabPlacement, TeamBasicType } from '~/types'

import { oauthAuthorizeLogic } from './oauthAuthorizeLogic'

// A fragment, so following the redirect does not navigate the test page away.
const REDIRECT_TO = '#oauth-callback'
const ERROR_REDIRECT_TO = 'https://app.example.com/callback?error=server_error&state=example-state'
const IPAD_USER_AGENT =
    'Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/605.1.15 (KHTML, like Gecko) Version/17.0 Safari/605.1.15'
const ANDROID_TABLET_USER_AGENT =
    'Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36'

describe('oauthAuthorizeLogic setup tab for a new connector signup', () => {
    let logic: ReturnType<typeof oauthAuthorizeLogic.build>
    let grantRequests: Record<string, any>[]
    let grantReleased: Promise<void>
    let setupTab: { opener: Window | null; location: { href: string }; closed: boolean; close: () => void }
    let openedTabs: [string | URL | undefined, string | undefined][]
    let windowOpen: jest.SpyInstance
    let captured: unknown[][]

    const recordGrant: MockSignature = async ({ request }) => {
        await grantReleased
        grantRequests.push((await request.json()) as Record<string, any>)
        return [200, { redirect_to: REDIRECT_TO }]
    }

    const mountWithSetupTab = async (placement: OAuthSetupTabPlacement | undefined): Promise<void> => {
        window.POSTHOG_APP_CONTEXT = {
            ...window.POSTHOG_APP_CONTEXT,
            oauth_connect_setup_tab: placement,
            oauth_application: {
                name: 'Example app',
                client_id: 'example-client',
                is_verified: true,
                logo_uri: null,
                required_scopes: [],
            },
        } as AppContext
        logic = oauthAuthorizeLogic()
        logic.mount()
        logic.actions.loadAllTeamsSuccess([
            { id: MOCK_TEAM_ID, name: 'Current project', organization: MOCK_ORGANIZATION_ID },
        ] as TeamBasicType[])
        await expectLogic(logic, () => logic.actions.loadOAuthApplication()).toFinishAllListeners()
    }

    const signedInUntil = (expiresAt: string | null): void =>
        userLogic.actions.loadUserSuccess({ ...MOCK_DEFAULT_USER, sensitive_session_expires_at: expiresAt })

    const onTouchDevice = (userAgent: string): void => {
        jest.spyOn(navigator, 'userAgent', 'get').mockReturnValue(userAgent)
        Object.defineProperty(navigator, 'maxTouchPoints', { value: 5, configurable: true })
    }

    const notOpenedEvents = (): unknown[][] => captured.filter(([event]) => event === 'oauth_setup_tab_not_opened')

    beforeEach(() => {
        grantRequests = []
        grantReleased = Promise.resolve()
        useMocks({
            get: { '/api/users/@me/': MOCK_DEFAULT_USER },
            post: { '/oauth/authorize/': recordGrant },
        })
        initKeaTests()
        userLogic.mount()
        userLogic.actions.loadUserSuccess(MOCK_DEFAULT_USER)
        openedTabs = []
        setupTab = {
            opener: window,
            location: { href: '' },
            closed: false,
            close: () => {
                setupTab.closed = true
            },
        }
        windowOpen = jest.spyOn(window, 'open').mockImplementation((url?: string | URL, target?: string) => {
            openedTabs.push([url, target])
            return setupTab as unknown as Window
        })
        captured = []
        jest.spyOn(posthog, 'capture').mockImplementation((...args) => {
            captured.push(args)
            return undefined
        })
    })

    afterEach(() => {
        jest.restoreAllMocks()
        delete (navigator as any).maxTouchPoints
        window.location.hash = ''
        logic.unmount()
        delete (window as any).POSTHOG_APP_CONTEXT
    })

    it('opens the tab while Authorize is handled, and sends it to the setup page once access is granted', async () => {
        await mountWithSetupTab('new_tab')
        let releaseGrant = (): void => {}
        grantReleased = new Promise((resolve) => {
            releaseGrant = resolve
        })

        logic.actions.submitOauthAuthorization()
        expect(openedTabs).toEqual([['', '_blank']])
        expect(setupTab).toMatchObject({ opener: null, location: { href: '' } })

        releaseGrant()
        await expectLogic(logic).toFinishAllListeners()

        expect(setupTab).toMatchObject({
            closed: false,
            location: { href: `/oauth/setup?client_id=example-client&project_id=${MOCK_TEAM_ID}` },
        })
        expect(logic.values.redirectUrl).toBe(REDIRECT_TO)
    })

    it.each([{ placement: undefined }, { placement: 'same_tab' as const }])(
        'with the placement set to $placement, grants access without opening a tab',
        async ({ placement }) => {
            await mountWithSetupTab(placement)

            await expectLogic(logic, () => logic.actions.submitOauthAuthorization()).toFinishAllListeners()

            expect(openedTabs).toEqual([])
            expect(notOpenedEvents()).toEqual([])
            expect(grantRequests).toHaveLength(1)
            expect(logic.values.redirectUrl).toBe(REDIRECT_TO)
        }
    )

    it.each([
        { outcome: 'the grant fails', status: 400, body: { error: 'invalid_scope' }, redirectUrl: '' },
        {
            outcome: 'the app gets an error in place of a code',
            status: 200,
            body: { redirect_to: ERROR_REDIRECT_TO },
            redirectUrl: ERROR_REDIRECT_TO,
        },
        {
            outcome: 'the setup page cannot load in it',
            status: 200,
            body: { redirect_to: REDIRECT_TO },
            redirectUrl: REDIRECT_TO,
            navigationFails: true,
        },
    ])('closes the tab when $outcome', async ({ status, body, redirectUrl, navigationFails }) => {
        jest.spyOn(lemonToast, 'error').mockImplementation(jest.fn())
        useMocks({ post: { '/oauth/authorize/': () => [status, body] } })
        await mountWithSetupTab('new_tab')
        if (navigationFails) {
            setupTab.location = {
                get href() {
                    return ''
                },
                set href(_url: string) {
                    throw new DOMException('The navigation was blocked.', 'SecurityError')
                },
            }
        }

        await expectLogic(logic, () => logic.actions.submitOauthAuthorization()).toFinishAllListeners()

        expect(setupTab).toMatchObject({ closed: true, location: { href: '' } })
        expect(logic.values.redirectUrl).toBe(redirectUrl)
    })

    it.each([
        {
            situation: 'the browser blocks it',
            reason: 'blocked',
            prepare: (): void => void windowOpen.mockReturnValue(null),
        },
        {
            situation: 'the sign-in is about to expire',
            reason: 'reauthentication',
            prepare: (): void => signedInUntil(dayjs().toISOString()),
        },
        {
            situation: 'a step-up sign-in is pending',
            reason: 'reauthentication',
            prepare: (): void => signedInUntil(null),
        },
        {
            situation: 'an iPad asks for desktop sites',
            reason: 'touch_device',
            prepare: (): void => onTouchDevice(IPAD_USER_AGENT),
        },
        {
            situation: 'an Android tablet asks for desktop sites',
            reason: 'touch_device',
            prepare: (): void => onTouchDevice(ANDROID_TABLET_USER_AGENT),
        },
    ])(
        'without a tab when $situation, reports $reason and still sends the person to the app',
        async ({ reason, prepare }) => {
            await mountWithSetupTab('new_tab')
            prepare()

            await expectLogic(logic, () => logic.actions.submitOauthAuthorization()).toFinishAllListeners()

            expect(notOpenedEvents()).toEqual([
                [
                    'oauth_setup_tab_not_opened',
                    expect.objectContaining({ oauth_client_id: 'example-client', reason }),
                    { transport: 'sendBeacon' },
                ],
            ])
            expect(grantRequests).toHaveLength(1)
            expect(logic.values.redirectUrl).toBe(REDIRECT_TO)
        }
    )
})
