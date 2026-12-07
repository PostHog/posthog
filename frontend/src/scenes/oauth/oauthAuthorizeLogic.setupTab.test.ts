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
const IPAD_USER_AGENT =
    'Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/605.1.15 (KHTML, like Gecko) Version/17.0 Safari/605.1.15'

describe('oauthAuthorizeLogic setup tab for a new connector signup', () => {
    let logic: ReturnType<typeof oauthAuthorizeLogic.build>
    let grantRequests: Record<string, any>[]
    let grantReleased: Promise<void>
    let setupTab: { opener: Window | null; location: { href: string }; close: jest.Mock }
    let windowOpen: jest.SpyInstance
    let capture: jest.SpyInstance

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

    const notOpenedEvents = (): unknown[][] =>
        capture.mock.calls.filter(([event]) => event === 'oauth_setup_tab_not_opened')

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
        setupTab = { opener: window, location: { href: '' }, close: jest.fn() }
        windowOpen = jest.spyOn(window, 'open').mockReturnValue(setupTab as unknown as Window)
        capture = jest.spyOn(posthog, 'capture').mockImplementation(() => undefined)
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
        expect(windowOpen).toHaveBeenCalledWith('', '_blank')
        expect(setupTab.location.href).toBe('')

        releaseGrant()
        await expectLogic(logic).toFinishAllListeners()

        expect(setupTab).toMatchObject({
            opener: null,
            location: { href: `/oauth/setup?client_id=example-client&project_id=${MOCK_TEAM_ID}` },
        })
        expect(setupTab.close).not.toHaveBeenCalled()
        expect(logic.values.redirectUrl).toBe(REDIRECT_TO)
    })

    it.each([{ placement: undefined }, { placement: 'same_tab' as const }])(
        'with the placement set to $placement, grants access without opening a tab',
        async ({ placement }) => {
            await mountWithSetupTab(placement)

            await expectLogic(logic, () => logic.actions.submitOauthAuthorization()).toFinishAllListeners()

            expect(windowOpen).not.toHaveBeenCalled()
            expect(notOpenedEvents()).toEqual([])
            expect(grantRequests).toHaveLength(1)
            expect(logic.values.redirectUrl).toBe(REDIRECT_TO)
        }
    )

    it('closes the tab when the grant fails', async () => {
        jest.spyOn(lemonToast, 'error').mockImplementation(jest.fn())
        useMocks({ post: { '/oauth/authorize/': () => [400, { error: 'invalid_scope' }] } })
        await mountWithSetupTab('new_tab')

        await expectLogic(logic, () => logic.actions.submitOauthAuthorization()).toFinishAllListeners()

        expect(setupTab.close).toHaveBeenCalledTimes(1)
        expect(setupTab.location.href).toBe('')
        expect(logic.values.isRedirecting).toBe(false)
    })

    it.each([
        { reason: 'blocked', prepare: (): void => void windowOpen.mockReturnValue(null) },
        {
            reason: 'reauthentication',
            prepare: (): void =>
                userLogic.actions.loadUserSuccess({
                    ...MOCK_DEFAULT_USER,
                    sensitive_session_expires_at: dayjs().toISOString(),
                }),
        },
        {
            reason: 'touch_device',
            prepare: (): void => {
                jest.spyOn(navigator, 'userAgent', 'get').mockReturnValue(IPAD_USER_AGENT)
                Object.defineProperty(navigator, 'maxTouchPoints', { value: 5, configurable: true })
            },
        },
    ])('without a tab ($reason), reports why and still sends the person to the app', async ({ reason, prepare }) => {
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
    })
})
