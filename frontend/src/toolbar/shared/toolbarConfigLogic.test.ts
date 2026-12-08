import { expectLogic } from 'kea-test-utils'

import { getToolbarRuntime } from 'lib/toolbar/toolbarRuntime'

import { resumeKeaLoadersErrors, silenceKeaLoadersErrors } from '~/initKea'
import { initKeaTests } from '~/test/init'
import { canonicalizeApiHost, canonicalizeUiHost, toolbarConfigLogic } from '~/toolbar/shared/toolbarConfigLogic'
import { toolbarFetch, toolbarUploadMedia } from '~/toolbar/shared/toolbarFetch'
import {
    cleanToolbarAuthHash,
    OAUTH_LOCALSTORAGE_KEY,
    PKCE_STORAGE_KEY,
    readToolbarAuthHash,
} from '~/toolbar/shared/utils'

// The toolbar logger mirrors intentional error/auth paths to the console (its job on
// customer pages); tests exercise those paths on purpose, so stub the boundary.
jest.mock('~/toolbar/shared/toolbarLogger', () => ({
    toolbarLogger: { debug: jest.fn(), info: jest.fn(), warn: jest.fn(), error: jest.fn() },
}))

// The toolbar calls `global.fetch` directly (not the app api client / MSW). Reassign the mock per
// test in beforeEach — the MSW jest harness installs its own `global.fetch` in a global beforeAll,
// which runs after this module loads and would otherwise clobber a top-level assignment.
const installFetchMock = (): void => {
    global.fetch = jest.fn(() =>
        Promise.resolve({
            ok: true,
            status: 200,
            json: () => Promise.resolve([]),
        } as any as Response)
    )
}

/** Mock fetch so the HEAD check succeeds and then the token exchange succeeds. */
function mockTokenExchangeSuccess(): void {
    ;(global.fetch as jest.Mock).mockImplementation((url: string) => {
        if (typeof url === 'string' && url.endsWith('/toolbar_oauth/check')) {
            return Promise.resolve({ ok: true, status: 200 })
        }
        return Promise.resolve({
            ok: true,
            status: 200,
            json: () => Promise.resolve({ access_token: 'new-access', refresh_token: 'new-refresh', expires_in: 3600 }),
        })
    })
}

describe('toolbar toolbarConfigLogic', () => {
    // These suites intentionally reject requests to exercise error states; the
    // failures are asserted via authStatus/values, so skip the global loader logging.
    beforeAll(silenceKeaLoadersErrors)
    afterAll(resumeKeaLoadersErrors)

    let mockOpen: jest.SpyInstance
    let consoleSpies: jest.SpyInstance[]

    beforeEach(() => {
        // The auth/config failure-path tests intentionally exercise toolbarLogger, which
        // logs to the console by design. Module-mocking it doesn't work here: the MSW
        // setup chain preloads toolbarConfigLogic (via heatmapDataLogic) before any
        // test-file jest.mock registration.
        consoleSpies = [
            jest.spyOn(console, 'error').mockImplementation(),
            jest.spyOn(console, 'warn').mockImplementation(),
            jest.spyOn(console, 'info').mockImplementation(),
        ]
        initKeaTests()
        localStorage.clear()
        sessionStorage.clear()
        // Install the fetch mock after initKeaTests so its mount-time /_preflight/ call isn't
        // counted by tests that assert on global.fetch.mock.calls.
        installFetchMock()
        mockOpen = jest.spyOn(window, 'open').mockReturnValue({} as Window)
    })

    afterEach(() => {
        mockOpen.mockRestore()
        consoleSpies.forEach((spy) => spy.mockRestore())
        // Safety net for tests that call silenceKeaLoadersErrors() inline
        resumeKeaLoadersErrors()
    })

    it('is not authenticated without any token', () => {
        const logic = toolbarConfigLogic.build({ apiURL: 'http://localhost' })
        logic.mount()
        expectLogic(logic).toMatchValues({ isAuthenticated: false })
    })

    it.each([
        ['with the project it is scoped to', { teamId: 2, projectId: 1 }, true],
        ['without a project, as an older toolbar stored its params', {}, false],
    ])('is authenticated with an accessToken %s: %s', (_label, project, expected) => {
        localStorage.setItem(OAUTH_LOCALSTORAGE_KEY, JSON.stringify({ accessToken: 'pha_oauth_token' }))
        const logic = toolbarConfigLogic.build({
            apiURL: 'http://localhost',
            accessToken: 'pha_oauth_token',
            refreshToken: 'phr_refresh',
            clientId: 'client-id',
            ...project,
        })
        logic.mount()
        expectLogic(logic).toMatchValues({ isAuthenticated: expected })
        expect(localStorage.getItem(OAUTH_LOCALSTORAGE_KEY) !== null).toBe(expected)
    })

    it('setOAuthTokens updates tokens', () => {
        const logic = toolbarConfigLogic.build({ apiURL: 'http://localhost' })
        logic.mount()

        expectLogic(logic, () => {
            logic.actions.setOAuthTokens('pha_new', 'phr_new', 'client-123', { teamId: 2, projectId: 1 })
        }).toMatchValues({
            accessToken: 'pha_new',
            project: { teamId: 2, projectId: 1 },
            refreshToken: 'phr_new',
            clientId: 'client-123',
            isAuthenticated: true,
        })
    })

    it('logout clears all tokens', () => {
        const logic = toolbarConfigLogic.build({
            apiURL: 'http://localhost',
            accessToken: 'access',
            teamId: 2,
            projectId: 1,
            refreshToken: 'refresh',
            clientId: 'client',
        })
        logic.mount()

        expectLogic(logic, () => {
            logic.actions.logout()
        }).toMatchValues({
            accessToken: null,
            refreshToken: null,
            clientId: null,
            isAuthenticated: false,
        })
    })

    it('tokenExpired clears OAuth tokens', () => {
        const logic = toolbarConfigLogic.build({
            apiURL: 'http://localhost',
            accessToken: 'access',
            teamId: 2,
            projectId: 1,
            refreshToken: 'refresh',
            clientId: 'client',
        })
        logic.mount()

        expectLogic(logic, () => {
            logic.actions.tokenExpired()
        }).toMatchValues({
            accessToken: null,
            refreshToken: null,
            clientId: null,
            isAuthenticated: false,
        })
    })

    it('normalizes uiHost to not end with a slash', () => {
        const logic = toolbarConfigLogic.build({
            posthog: { config: { ui_host: 'https://selfhosted.example.com/' } } as any,
        } as any)
        logic.mount()
        expect(logic.values.uiHost).toBe('https://selfhosted.example.com')
    })

    describe('uiHost resolution', () => {
        it('prefers explicit uiHost prop over everything else', () => {
            const logic = toolbarConfigLogic.build({
                uiHost: 'https://us.posthog.com',
                posthog: { requestRouter: { uiHost: 'https://should-not-be-used.com' }, config: {} } as any,
            } as any)
            logic.mount()
            expect(logic.values.uiHost).toBe('https://us.posthog.com')
        })

        it.each([
            ['https://us.posthog.com', 'https://us.posthog.com'],
            ['https://eu.posthog.com', 'https://eu.posthog.com'],
        ])('uses requestRouter.uiHost when no explicit uiHost prop', (requestRouterUiHost, expected) => {
            const logic = toolbarConfigLogic.build({
                apiURL: 'http://should-not-be-used',
                posthog: { requestRouter: { uiHost: requestRouterUiHost }, config: {} } as any,
            } as any)
            logic.mount()
            expect(logic.values.uiHost).toBe(expected)
        })

        it('uses requestRouter.uiHost even when apiURL is a reverse proxy', () => {
            const logic = toolbarConfigLogic.build({
                apiURL: 'https://myproxy.example.com/ingest',
                posthog: { requestRouter: { uiHost: 'https://us.posthog.com' }, config: {} } as any,
            } as any)
            logic.mount()
            expect(logic.values.uiHost).toBe('https://us.posthog.com')
        })

        it('falls back to ui_host config when no requestRouter', () => {
            const logic = toolbarConfigLogic.build({
                posthog: {
                    config: { ui_host: 'https://my-posthog.example.com' },
                } as any,
            } as any)
            logic.mount()
            expect(logic.values.uiHost).toBe('https://my-posthog.example.com')
        })

        it('falls back to apiURL when no requestRouter and no ui_host', () => {
            const logic = toolbarConfigLogic.build({
                apiURL: 'https://selfhosted.example.com',
                posthog: { config: {} } as any,
            } as any)
            logic.mount()
            expect(logic.values.uiHost).toBe('https://selfhosted.example.com')
        })

        it.each(['javascript:alert(1)//', 'data:text/html,<script>alert(1)</script>', 'vbscript:msgbox'])(
            'rejects uiHost with dangerous scheme: %s',
            (maliciousHost) => {
                const logic = toolbarConfigLogic.build({
                    uiHost: maliciousHost,
                    apiURL: 'https://fallback.example.com',
                    posthog: { config: {} } as any,
                } as any)
                logic.mount()
                // Should fall through to apiURL instead of using the malicious value
                expect(logic.values.uiHost).toBe('https://fallback.example.com')
            }
        )

        it('accepts valid https uiHost', () => {
            const logic = toolbarConfigLogic.build({
                uiHost: 'https://app.posthog.com',
                apiURL: 'https://fallback.example.com',
            } as any)
            logic.mount()
            expect(logic.values.uiHost).toBe('https://app.posthog.com')
        })

        it('accepts valid http uiHost', () => {
            const logic = toolbarConfigLogic.build({
                uiHost: 'http://localhost:8000',
                apiURL: 'https://fallback.example.com',
            } as any)
            logic.mount()
            expect(logic.values.uiHost).toBe('http://localhost:8000')
        })
    })

    describe('authenticate confirm modal gating', () => {
        it.each([
            ['https://us.posthog.com', true],
            ['https://eu.posthog.com', true],
            ['https://app.posthog.com', true], // legacy canonical
            ['https://selfhosted.example.com', false],
            ['http://us.posthog.com', false], // http scheme is not trusted
            ['https://us.posthog.com.evil.com', false],
        ])('isTrustedUiHost("%s") === %s', (uiHost, expected) => {
            const logic = toolbarConfigLogic.build({ uiHost } as any)
            logic.mount()
            expect(logic.values.isTrustedUiHost).toBe(expected)
        })

        it('skips the confirm modal and authenticates directly for PostHog Cloud hosts', async () => {
            mockTokenExchangeSuccess()
            const logic = toolbarConfigLogic.build({ uiHost: 'https://us.posthog.com' } as any)
            logic.mount()
            // Trusted hosts skip the HEAD check so authStatus stays idle
            await expectLogic(logic).delay(0).toMatchValues({ authStatus: 'idle' })

            await expectLogic(logic, () => {
                logic.actions.authenticate()
            }).toMatchValues({ authConfirmModalVisible: false })
        })

        it('opens the confirm modal for non-PostHog hosts', async () => {
            mockTokenExchangeSuccess()
            const logic = toolbarConfigLogic.build({ uiHost: 'https://selfhosted.example.com' } as any)
            logic.mount()
            await expectLogic(logic).delay(0).toMatchValues({ authStatus: 'idle' })

            await expectLogic(logic, () => {
                logic.actions.authenticate()
            }).toMatchValues({ authConfirmModalVisible: true })
        })

        it('confirmAuthenticate opens the config modal when authStatus flipped to error after modal was shown', async () => {
            // Simulate: user opened the modal, then the in-flight reachability check failed
            // before they clicked Continue. The rejecting fetch also fails the mounted
            // preflight loader, which kea-loaders would log.
            silenceKeaLoadersErrors()
            ;(global.fetch as jest.Mock).mockImplementation(() => Promise.reject(new Error('network')))
            const logic = toolbarConfigLogic.build({ uiHost: 'https://selfhosted.example.com' } as any)
            logic.mount()
            await expectLogic(logic).delay(0).toMatchValues({ authStatus: 'error' })

            await expectLogic(logic, () => {
                logic.actions.confirmAuthenticate()
            }).toMatchValues({
                authStatus: 'error',
                uiHostConfigModalVisible: true,
            })
            // Should not have progressed to authenticating or set PKCE.
            expect(localStorage.getItem(PKCE_STORAGE_KEY)).toBeNull()
        })

        it('confirmAuthenticate is a no-op while authStatus is checking', async () => {
            // Never-resolving fetch keeps status stuck in 'checking'.
            ;(global.fetch as jest.Mock).mockImplementation(() => new Promise(() => {}))
            const logic = toolbarConfigLogic.build({ uiHost: 'https://selfhosted.example.com' } as any)
            logic.mount()
            expect(logic.values.authStatus).toBe('checking')

            await expectLogic(logic, () => {
                logic.actions.confirmAuthenticate()
            }).toMatchValues({
                authStatus: 'checking',
                uiHostConfigModalVisible: false,
            })
            expect(localStorage.getItem(PKCE_STORAGE_KEY)).toBeNull()
        })

        it('confirmAuthenticate ignores re-entrant calls while already authenticating', async () => {
            const logic = toolbarConfigLogic.build({ uiHost: 'https://us.posthog.com' } as any)
            logic.mount()
            await expectLogic(logic).delay(0).toMatchValues({ authStatus: 'idle' })

            // Synthesize the race: set status to 'authenticating' (as the first
            // confirmAuthenticate would) and verify a second click bails out
            // without capturing the toolbar-authenticate event or touching PKCE.
            logic.actions.setAuthStatus('authenticating')
            logic.actions.confirmAuthenticate()

            await expectLogic(logic).delay(0)
            expect(localStorage.getItem(PKCE_STORAGE_KEY)).toBeNull()
        })
    })

    describe('reachability check gating', () => {
        it('skips the HEAD check entirely for trusted PostHog Cloud hosts', () => {
            const logic = toolbarConfigLogic.build({ uiHost: 'https://us.posthog.com' } as any)
            logic.mount()
            expect(logic.values.authStatus).toBe('idle')
            // No HEAD request was fired.
            const headCalls = (global.fetch as jest.Mock).mock.calls.filter(
                (c) => typeof c[0] === 'string' && c[0].endsWith('/toolbar_oauth/check')
            )
            expect(headCalls).toHaveLength(0)
        })

        it('skips the HEAD check when already authenticated and no pending code exchange', () => {
            const logic = toolbarConfigLogic.build({
                uiHost: 'https://selfhosted.example.com',
                accessToken: 'pha_existing',
                teamId: 2,
                projectId: 1,
                refreshToken: 'phr_existing',
                clientId: 'client',
            } as any)
            logic.mount()
            expect(logic.values.authStatus).toBe('idle')
            const headCalls = (global.fetch as jest.Mock).mock.calls.filter(
                (c) => typeof c[0] === 'string' && c[0].endsWith('/toolbar_oauth/check')
            )
            expect(headCalls).toHaveLength(0)
        })

        it('runs the HEAD check for untrusted hosts that are not authenticated yet', () => {
            const logic = toolbarConfigLogic.build({ uiHost: 'https://selfhosted.example.com' } as any)
            logic.mount()
            expect(logic.values.authStatus).toBe('checking')
            const headCalls = (global.fetch as jest.Mock).mock.calls.filter(
                (c) => typeof c[0] === 'string' && c[0].endsWith('/toolbar_oauth/check')
            )
            expect(headCalls).toHaveLength(1)
        })

        it('runs the HEAD check when a pending code exchange is present, even if already authenticated', () => {
            window.history.pushState(
                {},
                '',
                '/#__posthog_toolbar=code:abc,client_id:xyz,team_id:2,project_id:1,iss:http%3A%2F%2Flocalhost'
            )
            const logic = toolbarConfigLogic.build({
                uiHost: 'https://selfhosted.example.com',
                accessToken: 'pha_existing',
                teamId: 2,
                projectId: 1,
                refreshToken: 'phr_existing',
                clientId: 'client',
            } as any)
            logic.mount()
            expect(logic.values.authStatus).toBe('checking')
            window.history.pushState({}, '', '/')
        })
    })

    describe('canonicalizeUiHost', () => {
        it.each([
            // valid
            ['https://us.posthog.com', 'https://us.posthog.com'],
            ['https://us.posthog.com/', 'https://us.posthog.com'],
            ['HTTPS://US.POSTHOG.COM', 'https://us.posthog.com'], // lowercased
            ['https://us.posthog.com:443', 'https://us.posthog.com'], // default port stripped
            ['https://us.posthog.com/some/path?q=1#hash', 'https://us.posthog.com'], // origin only
            ['http://localhost:8000', 'http://localhost:8000'],
            // rejected (returns null)
            ['', null],
            [undefined, null],
            ['javascript:alert(1)', null],
            ['data:text/html,<script>alert(1)</script>', null],
            ['blob:https://us.posthog.com/abc', null],
            ['https://us.posthog.com@evil.com', null], // userinfo rejected
            ['https://user:pass@us.posthog.com', null], // userinfo rejected
            ['not a url', null],
            ['//protocol-relative.example.com', null],
        ])('canonicalizeUiHost(%p) === %p', (input, expected) => {
            expect(canonicalizeUiHost(input as any)).toBe(expected)
        })
    })

    describe('OAuth localStorage restoration', () => {
        it('restores OAuth from localStorage when no tokens in props (trusted host)', () => {
            localStorage.setItem(
                OAUTH_LOCALSTORAGE_KEY,
                JSON.stringify({
                    accessToken: 'stored-access',
                    teamId: 2,
                    projectId: 1,
                    refreshToken: 'stored-refresh',
                    clientId: 'stored-client',
                    uiHost: 'https://us.posthog.com',
                })
            )
            const logic = toolbarConfigLogic.build({ uiHost: 'https://us.posthog.com' } as any)
            logic.mount()

            expectLogic(logic).toMatchValues({
                accessToken: 'stored-access',
                project: { teamId: 2, projectId: 1 },
                refreshToken: 'stored-refresh',
                clientId: 'stored-client',
                isAuthenticated: true,
            })
        })

        it('restores OAuth tokens when stored uiHost matches current uiHost', () => {
            localStorage.setItem(
                OAUTH_LOCALSTORAGE_KEY,
                JSON.stringify({
                    accessToken: 'stored-access',
                    teamId: 2,
                    projectId: 1,
                    refreshToken: 'stored-refresh',
                    clientId: 'stored-client',
                    uiHost: 'http://localhost',
                })
            )
            const logic = toolbarConfigLogic.build({ apiURL: 'http://localhost' })
            logic.mount()

            expectLogic(logic).toMatchValues({
                accessToken: 'stored-access',
                project: { teamId: 2, projectId: 1 },
                isAuthenticated: true,
            })
        })

        it('restores a stored access token that has no refresh token (impersonation)', () => {
            localStorage.setItem(
                OAUTH_LOCALSTORAGE_KEY,
                JSON.stringify({
                    accessToken: 'stored-access',
                    teamId: 2,
                    projectId: 1,
                    clientId: 'stored-client',
                    uiHost: 'http://localhost',
                })
            )
            const logic = toolbarConfigLogic.build({ apiURL: 'http://localhost' })
            logic.mount()

            expectLogic(logic).toMatchValues({
                accessToken: 'stored-access',
                project: { teamId: 2, projectId: 1 },
                refreshToken: null,
                isAuthenticated: true,
            })
        })

        it('discards stored OAuth tokens when uiHost does not match', () => {
            localStorage.setItem(
                OAUTH_LOCALSTORAGE_KEY,
                JSON.stringify({
                    accessToken: 'stored-access',
                    teamId: 2,
                    projectId: 1,
                    refreshToken: 'stored-refresh',
                    clientId: 'stored-client',
                    uiHost: 'https://us.posthog.com',
                })
            )
            // apiURL resolves to http://localhost — different from stored uiHost
            const logic = toolbarConfigLogic.build({ apiURL: 'http://localhost' })
            logic.mount()

            expectLogic(logic).toMatchValues({
                accessToken: null,
                isAuthenticated: false,
            })
        })

        it('restores legacy tokens (no stored uiHost) on trusted PostHog Cloud hosts', () => {
            // Tokens stored before the uiHost binding was added
            localStorage.setItem(
                OAUTH_LOCALSTORAGE_KEY,
                JSON.stringify({
                    accessToken: 'legacy-access',
                    teamId: 2,
                    projectId: 1,
                    refreshToken: 'legacy-refresh',
                    clientId: 'legacy-client',
                })
            )
            const logic = toolbarConfigLogic.build({ uiHost: 'https://us.posthog.com' } as any)
            logic.mount()

            expectLogic(logic).toMatchValues({
                accessToken: 'legacy-access',
                project: { teamId: 2, projectId: 1 },
                isAuthenticated: true,
            })
        })

        it('discards legacy tokens (no stored uiHost) on untrusted hosts', () => {
            // Prevents an attacker from loading a victim's legacy token into a
            // maliciously-injected uiHost and exfiltrating it via subsequent API calls.
            const warnSpy = jest.spyOn(console, 'warn').mockImplementation(() => {})
            localStorage.setItem(
                OAUTH_LOCALSTORAGE_KEY,
                JSON.stringify({
                    accessToken: 'legacy-access',
                    teamId: 2,
                    projectId: 1,
                    refreshToken: 'legacy-refresh',
                    clientId: 'legacy-client',
                })
            )
            const logic = toolbarConfigLogic.build({ uiHost: 'https://evil.example.com' } as any)
            logic.mount()

            expectLogic(logic).toMatchValues({
                accessToken: null,
                isAuthenticated: false,
            })
            // Stale entry is cleaned up so we don't re-warn on every subsequent mount.
            expect(localStorage.getItem(OAUTH_LOCALSTORAGE_KEY)).toBeNull()
            warnSpy.mockRestore()
        })

        it('clears localStorage when the stored uiHost does not match the current uiHost', () => {
            const warnSpy = jest.spyOn(console, 'warn').mockImplementation(() => {})
            localStorage.setItem(
                OAUTH_LOCALSTORAGE_KEY,
                JSON.stringify({
                    accessToken: 'stored-access',
                    teamId: 2,
                    projectId: 1,
                    refreshToken: 'stored-refresh',
                    clientId: 'stored-client',
                    uiHost: 'https://us.posthog.com',
                })
            )
            const logic = toolbarConfigLogic.build({ apiURL: 'http://localhost' })
            logic.mount()
            expect(logic.values.accessToken).toBeNull()
            // Stale mismatched entry is purged — prevents log-noise on every mount
            // and prevents tokens from being accepted again if the user returns to
            // the originally-stored uiHost without re-authenticating in between.
            expect(localStorage.getItem(OAUTH_LOCALSTORAGE_KEY)).toBeNull()
            warnSpy.mockRestore()
        })

        it('tolerates trailing-slash / case differences between stored and current uiHost', () => {
            localStorage.setItem(
                OAUTH_LOCALSTORAGE_KEY,
                JSON.stringify({
                    accessToken: 'stored-access',
                    teamId: 2,
                    projectId: 1,
                    refreshToken: 'stored-refresh',
                    clientId: 'stored-client',
                    // Old toolbar wrote trailing slash + mixed case; the selector and
                    // canonicalizer should make this a no-op equivalence.
                    uiHost: 'HTTPS://US.POSTHOG.COM/',
                })
            )
            const logic = toolbarConfigLogic.build({ uiHost: 'https://us.posthog.com' } as any)
            logic.mount()
            expectLogic(logic).toMatchValues({
                accessToken: 'stored-access',
                project: { teamId: 2, projectId: 1 },
                isAuthenticated: true,
            })
        })

        it.each([
            [
                'fields that are not strings',
                { accessToken: 123, refreshToken: {}, clientId: null, uiHost: 'https://us.posthog.com' },
            ],
            [
                'no team or project, as stored before the toolbar pinned its project',
                { accessToken: 'stored-access', clientId: 'stored-client', uiHost: 'https://us.posthog.com' },
            ],
            [
                'a project id that is not a number',
                {
                    accessToken: 'stored-access',
                    clientId: 'stored-client',
                    teamId: 2,
                    projectId: '@current',
                    uiHost: 'https://us.posthog.com',
                },
            ],
        ])('discards stored tokens with %s', (_label, stored) => {
            localStorage.setItem(OAUTH_LOCALSTORAGE_KEY, JSON.stringify(stored))
            const logic = toolbarConfigLogic.build({ uiHost: 'https://us.posthog.com' } as any)
            logic.mount()
            expectLogic(logic).toMatchValues({ accessToken: null, isAuthenticated: false })
            expect(localStorage.getItem(OAUTH_LOCALSTORAGE_KEY)).toBeNull()
        })

        it('discards tokens when localStorage contains malformed JSON', () => {
            const warnSpy = jest.spyOn(console, 'warn').mockImplementation(() => {})
            localStorage.setItem(OAUTH_LOCALSTORAGE_KEY, '{not valid json')
            const logic = toolbarConfigLogic.build({ uiHost: 'https://us.posthog.com' } as any)
            logic.mount()
            expectLogic(logic).toMatchValues({ accessToken: null })
            expect(localStorage.getItem(OAUTH_LOCALSTORAGE_KEY)).toBeNull()
            warnSpy.mockRestore()
        })

        it('does not overwrite when accessToken already exists in props', () => {
            localStorage.setItem(
                OAUTH_LOCALSTORAGE_KEY,
                JSON.stringify({
                    accessToken: 'stored-access',
                    teamId: 2,
                    projectId: 1,
                    refreshToken: 'stored-refresh',
                    clientId: 'stored-client',
                })
            )
            const logic = toolbarConfigLogic.build({
                apiURL: 'http://localhost',
                accessToken: 'existing-access',
                teamId: 2,
                projectId: 1,
                refreshToken: 'existing-refresh',
                clientId: 'existing-client',
            })
            logic.mount()

            expectLogic(logic).toMatchValues({ accessToken: 'existing-access', isAuthenticated: true })
        })
    })

    describe('toolbar re-launch and token persistence', () => {
        afterEach(() => {
            window.history.pushState({}, '', '/')
        })

        it('restores tokens from OAuth localStorage when posthog-js re-launches without tokens', () => {
            // posthog-js overwrites _postHogToolbarParams on re-launch, losing tokens.
            // OAuth tokens are persisted separately in _postHogToolbarOAuth.
            localStorage.setItem(
                OAUTH_LOCALSTORAGE_KEY,
                JSON.stringify({
                    accessToken: 'stored-access',
                    teamId: 2,
                    projectId: 1,
                    refreshToken: 'stored-refresh',
                    clientId: 'stored-client',
                    uiHost: 'http://localhost',
                })
            )
            const logic = toolbarConfigLogic.build({
                apiURL: 'http://localhost',
                token: 'phc_test',
                // No accessToken — simulates posthog-js overwrite
            })
            logic.mount()

            expectLogic(logic).toMatchValues({
                accessToken: 'stored-access',
                project: { teamId: 2, projectId: 1 },
                refreshToken: 'stored-refresh',
                clientId: 'stored-client',
                isAuthenticated: true,
            })
        })

        it('does not restore stored tokens when props already include tokens', () => {
            localStorage.setItem(
                OAUTH_LOCALSTORAGE_KEY,
                JSON.stringify({
                    accessToken: 'old-stored',
                    teamId: 2,
                    projectId: 1,
                    refreshToken: 'old-stored-refresh',
                    clientId: 'old-stored-client',
                })
            )
            const logic = toolbarConfigLogic.build({
                apiURL: 'http://localhost',
                accessToken: 'props-access',
                teamId: 2,
                projectId: 1,
                refreshToken: 'props-refresh',
                clientId: 'props-client',
            })
            logic.mount()

            expectLogic(logic).toMatchValues({ accessToken: 'props-access' })
        })

        it('code exchange takes priority over stored tokens', async () => {
            // If a fresh code is in the hash, exchange it instead of restoring old tokens
            localStorage.setItem(
                OAUTH_LOCALSTORAGE_KEY,
                JSON.stringify({
                    accessToken: 'old-stored',
                    teamId: 2,
                    projectId: 1,
                    refreshToken: 'old-refresh',
                    clientId: 'old-client',
                })
            )
            localStorage.setItem(
                PKCE_STORAGE_KEY,
                JSON.stringify({ verifier: 'test-verifier', ts: Date.now(), uiHost: 'http://localhost' })
            )
            window.history.pushState(
                {},
                '',
                '/#__posthog_toolbar=code:fresh,client_id:new-client,team_id:2,project_id:1,iss:http%3A%2F%2Flocalhost'
            )
            mockTokenExchangeSuccess()

            const logic = toolbarConfigLogic.build({ apiURL: 'http://localhost' })
            logic.mount()

            await expectLogic(logic)
                .delay(0)
                .toMatchValues({
                    accessToken: 'new-access',
                    project: { teamId: 2, projectId: 1 },
                    refreshToken: 'new-refresh',
                    isAuthenticated: true,
                })
        })

        it('falls back to stored tokens when code exchange fails due to expired PKCE', async () => {
            const warnSpy = jest.spyOn(console, 'warn').mockImplementation(() => {})
            localStorage.setItem(
                OAUTH_LOCALSTORAGE_KEY,
                JSON.stringify({
                    accessToken: 'stored-access',
                    teamId: 2,
                    projectId: 1,
                    refreshToken: 'stored-refresh',
                    clientId: 'stored-client',
                    uiHost: 'http://localhost',
                })
            )
            // PKCE verifier expired
            localStorage.setItem(
                PKCE_STORAGE_KEY,
                JSON.stringify({ verifier: 'expired-verifier', ts: Date.now() - 11 * 60 * 1000 })
            )
            window.history.pushState(
                {},
                '',
                '/#__posthog_toolbar=code:stale,client_id:some-client,team_id:2,project_id:1,iss:http%3A%2F%2Flocalhost'
            )
            mockTokenExchangeSuccess()

            const logic = toolbarConfigLogic.build({ apiURL: 'http://localhost' })
            logic.mount()

            await expectLogic(logic)
                .delay(0)
                .toMatchValues({
                    accessToken: 'stored-access',
                    project: { teamId: 2, projectId: 1 },
                    refreshToken: 'stored-refresh',
                    clientId: 'stored-client',
                    isAuthenticated: true,
                })
            warnSpy.mockRestore()
        })

        it('signs out a token from toolbar params without a project when a stale code fails to exchange', async () => {
            const warnSpy = jest.spyOn(console, 'warn').mockImplementation(() => {})
            localStorage.removeItem(PKCE_STORAGE_KEY)
            window.history.pushState(
                {},
                '',
                '/#__posthog_toolbar=code:stale,client_id:some-client,team_id:2,project_id:1,iss:http%3A%2F%2Flocalhost'
            )

            const logic = toolbarConfigLogic.build({ apiURL: 'http://localhost', accessToken: 'legacy-access' })
            logic.mount()

            await expectLogic(logic).delay(0).toMatchValues({ accessToken: null, isAuthenticated: false })
            warnSpy.mockRestore()
        })

        it('falls back to stored tokens when no PKCE verifier exists', async () => {
            const warnSpy = jest.spyOn(console, 'warn').mockImplementation(() => {})
            localStorage.setItem(
                OAUTH_LOCALSTORAGE_KEY,
                JSON.stringify({
                    accessToken: 'stored-access',
                    teamId: 2,
                    projectId: 1,
                    refreshToken: 'stored-refresh',
                    clientId: 'stored-client',
                    uiHost: 'http://localhost',
                })
            )
            localStorage.removeItem(PKCE_STORAGE_KEY)
            window.history.pushState(
                {},
                '',
                '/#__posthog_toolbar=code:stale,client_id:some-client,team_id:2,project_id:1,iss:http%3A%2F%2Flocalhost'
            )

            const logic = toolbarConfigLogic.build({ apiURL: 'http://localhost' })
            logic.mount()

            await expectLogic(logic)
                .delay(0)
                .toMatchValues({
                    accessToken: 'stored-access',
                    project: { teamId: 2, projectId: 1 },
                    isAuthenticated: true,
                })
            warnSpy.mockRestore()
        })

        it('resets authStatus to idle after failed code exchange with fallback', async () => {
            const warnSpy = jest.spyOn(console, 'warn').mockImplementation(() => {})
            localStorage.setItem(
                OAUTH_LOCALSTORAGE_KEY,
                JSON.stringify({
                    accessToken: 'stored-access',
                    teamId: 2,
                    projectId: 1,
                    refreshToken: 'stored-refresh',
                    clientId: 'stored-client',
                    uiHost: 'http://localhost',
                })
            )
            localStorage.removeItem(PKCE_STORAGE_KEY)
            window.history.pushState(
                {},
                '',
                '/#__posthog_toolbar=code:stale,client_id:some-client,team_id:2,project_id:1,iss:http%3A%2F%2Flocalhost'
            )

            const logic = toolbarConfigLogic.build({ apiURL: 'http://localhost' })
            logic.mount()

            await expectLogic(logic).delay(0).toMatchValues({
                authStatus: 'idle',
                isAuthenticated: true,
            })
            warnSpy.mockRestore()
        })

        it('remains unauthenticated when code exchange fails and no stored tokens exist', async () => {
            const warnSpy = jest.spyOn(console, 'warn').mockImplementation(() => {})
            localStorage.removeItem(OAUTH_LOCALSTORAGE_KEY)
            localStorage.setItem(
                PKCE_STORAGE_KEY,
                JSON.stringify({ verifier: 'expired-verifier', ts: Date.now() - 11 * 60 * 1000 })
            )
            window.history.pushState(
                {},
                '',
                '/#__posthog_toolbar=code:stale,client_id:some-client,team_id:2,project_id:1,iss:http%3A%2F%2Flocalhost'
            )

            const logic = toolbarConfigLogic.build({ apiURL: 'http://localhost' })
            logic.mount()

            await expectLogic(logic).delay(0).toMatchValues({
                isAuthenticated: false,
                accessToken: null,
            })
            warnSpy.mockRestore()
        })

        it('setOAuthTokens persists to separate OAuth localStorage key with uiHost', () => {
            const logic = toolbarConfigLogic.build({ apiURL: 'http://localhost' })
            logic.mount()

            logic.actions.setOAuthTokens('new-access', 'new-refresh', 'new-client', { teamId: 2, projectId: 1 })

            const stored = JSON.parse(localStorage.getItem(OAUTH_LOCALSTORAGE_KEY) || '{}')
            expect(stored).toEqual({
                accessToken: 'new-access',
                teamId: 2,
                projectId: 1,
                refreshToken: 'new-refresh',
                clientId: 'new-client',
                uiHost: 'http://localhost',
            })
        })

        it('leaves the page storage alone when the browser extension mounts it', () => {
            const floatingToolbarSession = JSON.stringify({
                accessToken: 'page-access',
                teamId: 2,
                projectId: 1,
                refreshToken: 'page-refresh',
                clientId: 'page-client',
                uiHost: 'http://localhost',
            })
            localStorage.setItem(OAUTH_LOCALSTORAGE_KEY, floatingToolbarSession)
            const logic = toolbarConfigLogic.build({
                source: 'extension',
                uiHost: 'http://localhost',
                accessToken: 'extension-access',
                teamId: 2,
                projectId: 1,
                refreshToken: 'extension-refresh',
                clientId: 'extension-client',
            })
            logic.mount()

            logic.actions.setOAuthTokens('rotated-access', 'rotated-refresh', 'extension-client', {
                teamId: 2,
                projectId: 1,
            })
            expect(logic.values.accessToken).toEqual('rotated-access')
            logic.actions.tokenExpired()
            logic.actions.logout()

            expect(localStorage.getItem(OAUTH_LOCALSTORAGE_KEY)).toEqual(floatingToolbarSession)
            expect(localStorage.getItem('_postHogToolbarParams')).toBeNull()
        })

        it.each(['authenticate', 'confirmAuthenticate'] as const)(
            'expires the session instead of redirecting the page on %s when the browser extension mounts it',
            async (action) => {
                const pageHref = window.location.href
                const logic = toolbarConfigLogic.build({
                    source: 'extension',
                    uiHost: 'https://us.posthog.com',
                    accessToken: 'extension-access',
                    teamId: 2,
                    projectId: 1,
                    clientId: 'extension-client',
                })
                logic.mount()

                await expectLogic(logic, () => {
                    logic.actions[action]()
                })
                    .toDispatchActions(['tokenExpired'])
                    .toMatchValues({ accessToken: null, authStatus: 'idle' })

                expect(localStorage.getItem(PKCE_STORAGE_KEY)).toBeNull()
                expect(window.location.href).toEqual(pageHref)
            }
        )

        it('logout clears both localStorage keys', () => {
            const logic = toolbarConfigLogic.build({ apiURL: 'http://localhost' })
            logic.mount()

            // Authenticate first so tokens are persisted
            logic.actions.setOAuthTokens('access', 'refresh', 'client', { teamId: 2, projectId: 1 })
            expect(localStorage.getItem(OAUTH_LOCALSTORAGE_KEY)).not.toBeNull()

            logic.actions.logout()

            expect(localStorage.getItem(OAUTH_LOCALSTORAGE_KEY)).toBeNull()
            expect(localStorage.getItem('_postHogToolbarParams')).toBeNull()
            expect(localStorage.getItem(PKCE_STORAGE_KEY)).toBeNull()
        })

        it('tokenExpired clears OAuth localStorage key', () => {
            const logic = toolbarConfigLogic.build({ apiURL: 'http://localhost' })
            logic.mount()

            logic.actions.setOAuthTokens('access', 'refresh', 'client', { teamId: 2, projectId: 1 })
            expect(localStorage.getItem(OAUTH_LOCALSTORAGE_KEY)).not.toBeNull()

            logic.actions.tokenExpired()

            expect(localStorage.getItem(OAUTH_LOCALSTORAGE_KEY)).toBeNull()
        })

        it('survives mount/unmount/remount cycle with tokens intact', () => {
            // First mount: set tokens
            const logic1 = toolbarConfigLogic.build({ apiURL: 'http://localhost' })
            logic1.mount()
            logic1.actions.setOAuthTokens('persisted-access', 'persisted-refresh', 'persisted-client', {
                teamId: 2,
                projectId: 1,
            })
            logic1.unmount()
            expect(getToolbarRuntime()).toBeNull()

            // Second mount: tokens should be restored from OAuth localStorage
            const logic2 = toolbarConfigLogic.build({ apiURL: 'http://localhost' })
            logic2.mount()

            expectLogic(logic2).toMatchValues({
                accessToken: 'persisted-access',
                project: { teamId: 2, projectId: 1 },
                refreshToken: 'persisted-refresh',
                clientId: 'persisted-client',
                isAuthenticated: true,
            })
            expect(getToolbarRuntime()?.isAuthenticated()).toBe(true)
        })

        it('handles corrupted OAuth localStorage gracefully', () => {
            localStorage.setItem(OAUTH_LOCALSTORAGE_KEY, 'not-valid-json{{{')

            const logic = toolbarConfigLogic.build({ apiURL: 'http://localhost' })
            logic.mount()

            expectLogic(logic).toMatchValues({ isAuthenticated: false, accessToken: null })
        })

        it('handles partial OAuth localStorage data gracefully', () => {
            localStorage.setItem(OAUTH_LOCALSTORAGE_KEY, JSON.stringify({ accessToken: 'only-access' }))

            const logic = toolbarConfigLogic.build({ apiURL: 'http://localhost' })
            logic.mount()

            // Missing refreshToken and clientId — should not restore
            expectLogic(logic).toMatchValues({ isAuthenticated: false, accessToken: null })
        })
    })

    describe('token refresh on 401', () => {
        // The 401-first fetch mocks also fail the mounted preflight loader,
        // which kea-loaders would log
        beforeEach(silenceKeaLoadersErrors)
        afterEach(() => {
            resumeKeaLoadersErrors()
            setItemSpy?.mockRestore()
        })
        let setItemSpy: jest.SpyInstance | undefined

        it.each([
            ['storage has room', false],
            ['storage is full', true],
        ])('retries request with new token after successful refresh when %s', async (_, storageFull) => {
            if (storageFull) {
                setItemSpy = jest.spyOn(Storage.prototype, 'setItem').mockImplementation(() => {
                    throw new DOMException('The quota has been exceeded.', 'QuotaExceededError')
                })
            }
            const logic = toolbarConfigLogic.build({
                apiURL: 'http://localhost',
                accessToken: 'old-access',
                teamId: 2,
                projectId: 1,
                refreshToken: 'old-refresh',
                clientId: 'client-id',
            })
            logic.mount()

            let apiCallCount = 0
            ;(global.fetch as jest.Mock).mockImplementation((url: string) => {
                if (url.includes('toolbar_oauth_refresh')) {
                    return Promise.resolve({
                        ok: true,
                        status: 200,
                        json: () =>
                            Promise.resolve({
                                access_token: 'new-access',
                                refresh_token: 'new-refresh',
                                expires_in: 3600,
                            }),
                    })
                }
                apiCallCount++
                if (apiCallCount === 1) {
                    return Promise.resolve({ ok: false, status: 401, json: () => Promise.resolve({}) })
                }
                return Promise.resolve({
                    ok: true,
                    status: 200,
                    json: () => Promise.resolve({ results: ['data'] }),
                })
            })

            const response = await toolbarFetch('/api/projects/1/actions/')

            expect(response.status).toBe(200)
            expect(logic.values.accessToken).toBe('new-access')
            expect(logic.values.refreshToken).toBe('new-refresh')
            const refreshCall = (global.fetch as jest.Mock).mock.calls.find(([url]) =>
                url.includes('toolbar_oauth_refresh')
            )
            expect(refreshCall[1].redirect).toBe('error')
        })

        it('calls tokenExpired when refresh fails', async () => {
            const logic = toolbarConfigLogic.build({
                apiURL: 'http://localhost',
                accessToken: 'old-access',
                teamId: 2,
                projectId: 1,
                refreshToken: 'old-refresh',
                clientId: 'client-id',
            })
            logic.mount()
            ;(global.fetch as jest.Mock).mockImplementation((url: string) => {
                if (url.includes('toolbar_oauth_refresh')) {
                    return Promise.resolve({ ok: false, status: 400, json: () => Promise.resolve({}) })
                }
                return Promise.resolve({ ok: false, status: 401, json: () => Promise.resolve({}) })
            })

            await toolbarFetch('/api/projects/1/actions/')

            expect(logic.values.accessToken).toBeNull()
            expect(logic.values.isAuthenticated).toBe(false)
        })

        it('calls tokenExpired on 401 when there is no refresh token, without attempting a refresh', async () => {
            const logic = toolbarConfigLogic.build({
                apiURL: 'http://localhost',
                accessToken: 'imp-access',
                teamId: 2,
                projectId: 1,
                clientId: 'client-id',
            })
            logic.mount()

            let refreshAttempted = false
            ;(global.fetch as jest.Mock).mockImplementation((url: string) => {
                if (url.includes('toolbar_oauth_refresh')) {
                    refreshAttempted = true
                }
                return Promise.resolve({ ok: false, status: 401, json: () => Promise.resolve({}) })
            })

            await toolbarFetch('/api/projects/1/actions/')

            expect(refreshAttempted).toBe(false)
            expect(logic.values.accessToken).toBeNull()
            expect(logic.values.isAuthenticated).toBe(false)
        })

        it('does not retry when response is not 401', async () => {
            const logic = toolbarConfigLogic.build({
                apiURL: 'http://localhost',
                accessToken: 'access-token',
                teamId: 2,
                projectId: 1,
                refreshToken: 'refresh-token',
                clientId: 'client-id',
            })
            logic.mount()
            ;(global.fetch as jest.Mock).mockClear() // clear the uiHost check call from afterMount
            ;(global.fetch as jest.Mock).mockImplementation(() =>
                Promise.resolve({
                    ok: true,
                    status: 200,
                    json: () => Promise.resolve({ results: [] }),
                })
            )

            const response = await toolbarFetch('/api/projects/1/actions/')

            expect(response.status).toBe(200)
            // Only one fetch call (no refresh)
            expect((global.fetch as jest.Mock).mock.calls).toHaveLength(1)
            expect(logic.values.accessToken).toBe('access-token')
        })

        it('does not throw when a customer fetch wrapper resolves to undefined', async () => {
            const logic = toolbarConfigLogic.build({
                apiURL: 'http://localhost',
                accessToken: 'access-token',
                teamId: 2,
                projectId: 1,
                refreshToken: 'refresh-token',
                clientId: 'client-id',
            })
            logic.mount()
            // A site-level `window.fetch` wrapper that returns `undefined` instead of a Response
            // used to crash the OAuth chain with "Cannot read properties of undefined (reading 'status')".
            ;(global.fetch as jest.Mock).mockImplementation(() => Promise.resolve(undefined))

            const response = await toolbarFetch('/api/projects/1/actions/')

            // Normalized into a synthetic failed response so callers can degrade gracefully.
            expect(response).toBeInstanceOf(Response)
            expect(response.ok).toBe(false)
            expect(logic.values.accessToken).toBe('access-token')
        })
    })

    describe('authorization code extraction and hash cleanup', () => {
        let replaceStateSpy: jest.SpyInstance

        beforeEach(() => {
            replaceStateSpy = jest.spyOn(window.history, 'replaceState').mockImplementation(() => {})
            const pkcePayload = JSON.stringify({
                verifier: 'test-verifier',
                ts: Date.now(),
                uiHost: 'http://localhost',
            })
            localStorage.setItem(PKCE_STORAGE_KEY, pkcePayload)
        })

        afterEach(() => {
            replaceStateSpy.mockRestore()
            window.history.pushState({}, '', '/')
        })

        const setCloudPkce = (): void => {
            localStorage.setItem(
                PKCE_STORAGE_KEY,
                JSON.stringify({ verifier: 'test-verifier', ts: Date.now(), uiHost: 'https://us.posthog.com' })
            )
        }

        it.each([
            ['toolbar-only hash is fully removed', '#__posthog_toolbar=code:abc,client_id:xyz', '/'],
            [
                'preserves original fragment before toolbar param',
                '#section1&__posthog_toolbar=code:abc,client_id:xyz',
                '/#section1',
            ],
            [
                'preserves multi-part original fragment',
                '#/dashboard&tab=1&__posthog_toolbar=code:abc,client_id:xyz',
                '/#/dashboard&tab=1',
            ],
            ['handles percent-encoded delimiters', '#__posthog_toolbar=code%3Aabc%2Cclient_id%3Axyz', '/'],
            [
                'restores ? when toolbar param was the first hash query on a SPA route',
                '#/login?__posthog_toolbar=code:abc,client_id:xyz&foo=bar',
                '/#/login?foo=bar',
            ],
            [
                'preserves trailing hash query when toolbar param was last',
                '#/login?foo=bar&__posthog_toolbar=code:abc,client_id:xyz',
                '/#/login?foo=bar',
            ],
        ])('%s', (_label, hash, expectedUrl) => {
            jest.useFakeTimers()
            window.history.pushState({}, '', `/${hash}`)

            const logic = toolbarConfigLogic.build({ apiURL: 'http://localhost' })
            logic.mount()

            // Hash cleanup is deferred to avoid triggering SPA router re-renders
            expect(replaceStateSpy).not.toHaveBeenCalled()
            jest.advanceTimersByTime(500)
            expect(replaceStateSpy).toHaveBeenCalledWith(null, '', expectedUrl)
            jest.useRealTimers()
        })

        it('uses uiHost-derived URLs for token exchange', async () => {
            setCloudPkce()
            window.history.pushState(
                {},
                '',
                '/#__posthog_toolbar=code:abc,client_id:xyz,team_id:2,project_id:1,iss:https%3A%2F%2Fus.posthog.com'
            )
            mockTokenExchangeSuccess()

            const logic = toolbarConfigLogic.build({
                posthog: { config: { ui_host: 'https://us.posthog.com' } } as any,
            } as any)
            logic.mount()

            await expectLogic(logic)
                .delay(0)
                .toMatchValues({
                    accessToken: 'new-access',
                    project: { teamId: 2, projectId: 1 },
                    isAuthenticated: true,
                })

            // Trusted Cloud hosts skip the HEAD reachability check, so the first
            // fetch is the token exchange.
            const tokenExchangeCall = (global.fetch as jest.Mock).mock.calls[0]
            expect(tokenExchangeCall[0]).toBe('https://us.posthog.com/oauth/token/')
            expect(tokenExchangeCall[1].redirect).toBe('error')
            const body = new URLSearchParams(tokenExchangeCall[1].body)
            expect(body.get('redirect_uri')).toBe('https://us.posthog.com/toolbar_oauth/callback')
        })

        it.each([
            [
                'a code issued by a different host',
                { posthog: { config: { ui_host: 'https://us.posthog.com' } } },
                'https://us.posthog.com',
                ',iss:https%3A%2F%2Feu.posthog.com',
            ],
            ['a self-hosted callback that names no issuer', { apiURL: 'http://localhost' }, 'http://localhost', ''],
            [
                'a callback with no issuer on a Cloud hostname with a port',
                { posthog: { config: { ui_host: 'https://us.posthog.com:8443' } } },
                'https://us.posthog.com:8443',
                '',
            ],
        ])('does not exchange %s', async (_label, props, uiHost, issuerField) => {
            localStorage.setItem(
                PKCE_STORAGE_KEY,
                JSON.stringify({ verifier: 'test-verifier', ts: Date.now(), uiHost })
            )
            window.history.pushState(
                {},
                '',
                `/#__posthog_toolbar=code:abc,client_id:xyz,team_id:2,project_id:1${issuerField}`
            )
            mockTokenExchangeSuccess()

            const logic = toolbarConfigLogic.build(props as any)
            logic.mount()

            await expectLogic(logic).delay(0).toMatchValues({ accessToken: null, isAuthenticated: false })
            const urls = (global.fetch as jest.Mock).mock.calls.map(([url]) => url)
            expect(urls.filter((url) => url.includes('/oauth/token/'))).toEqual([])
            // The verifier stays for the sign-in that belongs to this host.
            expect(localStorage.getItem(PKCE_STORAGE_KEY)).not.toBeNull()
        })

        it('does not exchange a code when the callback names no project', async () => {
            window.history.pushState({}, '', '/#__posthog_toolbar=code:abc,client_id:xyz')
            mockTokenExchangeSuccess()

            const logic = toolbarConfigLogic.build({
                posthog: { config: { ui_host: 'https://us.posthog.com' } } as any,
            } as any)
            logic.mount()

            await expectLogic(logic).delay(0).toMatchValues({ accessToken: null, isAuthenticated: false })
            expect(global.fetch).not.toHaveBeenCalled()
        })

        it('authenticates when the token response has no refresh token (impersonation)', async () => {
            setCloudPkce()
            window.history.pushState({}, '', '/#__posthog_toolbar=code:abc,client_id:xyz,team_id:2,project_id:1')
            ;(global.fetch as jest.Mock).mockImplementation((url: string) => {
                if (typeof url === 'string' && url.endsWith('/toolbar_oauth/check')) {
                    return Promise.resolve({ ok: true, status: 200 })
                }
                // Impersonation-minted tokens are refresh-less by design.
                return Promise.resolve({
                    ok: true,
                    status: 200,
                    json: () => Promise.resolve({ access_token: 'imp-access', expires_in: 1800 }),
                })
            })

            const logic = toolbarConfigLogic.build({
                posthog: { config: { ui_host: 'https://us.posthog.com' } } as any,
            } as any)
            logic.mount()

            await expectLogic(logic)
                .delay(0)
                .toMatchValues({
                    accessToken: 'imp-access',
                    project: { teamId: 2, projectId: 1 },
                    refreshToken: null,
                    isAuthenticated: true,
                })
        })

        it('does not trigger temporaryToken migration during code exchange', async () => {
            window.history.pushState(
                {},
                '',
                '/#__posthog_toolbar=code:abc,client_id:xyz,team_id:2,project_id:1,iss:http%3A%2F%2Flocalhost'
            )
            mockTokenExchangeSuccess()

            const logic = toolbarConfigLogic.build({
                apiURL: 'http://localhost',
                temporaryToken: 'old-temp-token',
            })
            logic.mount()

            await expectLogic(logic).delay(0).toNotHaveDispatchedActions(['tokenExpired'])
        })

        it('cleans up localStorage PKCE key after exchange', async () => {
            window.history.pushState(
                {},
                '',
                '/#__posthog_toolbar=code:abc,client_id:xyz,team_id:2,project_id:1,iss:http%3A%2F%2Flocalhost'
            )
            mockTokenExchangeSuccess()

            const logic = toolbarConfigLogic.build({ apiURL: 'http://localhost' })
            logic.mount()

            // Wait for HEAD check + token exchange to complete
            await expectLogic(logic).delay(0)

            expect(localStorage.getItem(PKCE_STORAGE_KEY)).toBeNull()
        })

        const otherHostPkce = JSON.stringify({ verifier: 'v', ts: Date.now(), uiHost: 'https://us.posthog.com' })

        // The last column is what storage holds afterwards: only a live verifier for another host stays for its own callback.
        it.each([
            [
                'the verifier has expired',
                JSON.stringify({ verifier: 'v', ts: Date.now() - 11 * 60 * 1000, uiHost: 'http://localhost' }),
                null,
            ],
            ['the PKCE data is corrupted', 'not-valid-json{{{', null],
            ['no PKCE data exists', null, null],
            ['the verifier was created for another uiHost', otherHostPkce, otherHostPkce],
            ['the verifier names no uiHost', JSON.stringify({ verifier: 'v', ts: Date.now() }), null],
            [
                'an expired verifier was created for another uiHost',
                JSON.stringify({ verifier: 'v', ts: Date.now() - 11 * 60 * 1000, uiHost: 'https://us.posthog.com' }),
                null,
            ],
        ])('aborts token exchange when %s', async (_label, pkce, storedAfter) => {
            const warnSpy = jest.spyOn(console, 'warn').mockImplementation(() => {})
            if (pkce === null) {
                localStorage.removeItem(PKCE_STORAGE_KEY)
            } else {
                localStorage.setItem(PKCE_STORAGE_KEY, pkce)
            }

            window.history.pushState(
                {},
                '',
                '/#__posthog_toolbar=code:abc,client_id:xyz,team_id:2,project_id:1,iss:http%3A%2F%2Flocalhost'
            )
            mockTokenExchangeSuccess()

            const logic = toolbarConfigLogic.build({ apiURL: 'http://localhost' })
            logic.mount()

            await expectLogic(logic).delay(0).toMatchValues({ isAuthenticated: false })

            // HEAD check fires but token exchange does not
            expect((global.fetch as jest.Mock).mock.calls).toHaveLength(1)
            expect((global.fetch as jest.Mock).mock.calls[0][0]).toContain('/toolbar_oauth/check')
            expect(localStorage.getItem(PKCE_STORAGE_KEY)).toBe(storedAfter)
            warnSpy.mockRestore()
        })
    })

    describe('readToolbarAuthHash', () => {
        afterEach(() => {
            window.history.pushState({}, '', '/')
        })

        it('returns code and clientId from hash without modifying the URL', () => {
            window.history.pushState({}, '', '/#__posthog_toolbar=code:abc,client_id:xyz')
            const replaceStateSpy = jest.spyOn(window.history, 'replaceState')
            const result = readToolbarAuthHash()
            expect(result).toEqual({ code: 'abc', clientId: 'xyz', project: null, issuer: null })
            expect(replaceStateSpy).not.toHaveBeenCalled()
            replaceStateSpy.mockRestore()
        })

        it.each([
            ['empty hash', '/#', null],
            ['no hash at all', '/', null],
            ['unrelated hash', '/#some-other-hash', null],
            ['__posthog= without _toolbar', '/#__posthog=%7B%22action%22%3A%22ph_authorize%22%7D', null],
            ['missing code field', '/#__posthog_toolbar=client_id:xyz', null],
            ['missing client_id field', '/#__posthog_toolbar=code:abc', null],
            ['empty code value', '/#__posthog_toolbar=code:,client_id:xyz', null],
            ['similar-looking param that is not toolbar', '/#__posthog_toolbar_v2=code:abc,client_id:xyz', null],
        ])('returns null for: %s', (_label, url, expected) => {
            window.history.pushState({}, '', url)
            expect(readToolbarAuthHash()).toEqual(expected)
        })

        it.each([
            [
                'standard params',
                '/#__posthog_toolbar=code:abc,client_id:xyz',
                { code: 'abc', clientId: 'xyz', project: null, issuer: null },
            ],
            [
                'base64url-safe code with dashes and underscores',
                '/#__posthog_toolbar=code:a2gGQw68uN8fzaKelhTZZY-cuSDnP7H_x,client_id:QUKsGDyHrQqrbBwdMYaL2rmp2rPDfHJICOM5EZzY',
                {
                    code: 'a2gGQw68uN8fzaKelhTZZY-cuSDnP7H_x',
                    clientId: 'QUKsGDyHrQqrbBwdMYaL2rmp2rPDfHJICOM5EZzY',
                    project: null,
                    issuer: null,
                },
            ],
            [
                'team and project ids from the callback',
                '/#__posthog_toolbar=code:abc,client_id:xyz,team_id:2,project_id:1',
                { code: 'abc', clientId: 'xyz', project: { teamId: 2, projectId: 1 }, issuer: null },
            ],
            [
                'team and project ids followed by another hash param',
                '/#/login?__posthog_toolbar=code:abc,client_id:xyz,team_id:2,project_id:1&foo=bar',
                { code: 'abc', clientId: 'xyz', project: { teamId: 2, projectId: 1 }, issuer: null },
            ],
            [
                'percent-encoded team and project ids',
                '/#__posthog_toolbar=code%3Aabc%2Cclient_id%3Axyz%2Cteam_id%3A2%2Cproject_id%3A1',
                { code: 'abc', clientId: 'xyz', project: { teamId: 2, projectId: 1 }, issuer: null },
            ],
            [
                'the issuer from the callback',
                '/#/login?__posthog_toolbar=code:abc,client_id:xyz,team_id:2,project_id:1,iss:https%3A%2F%2Fus.posthog.com&foo=bar',
                {
                    code: 'abc',
                    clientId: 'xyz',
                    project: { teamId: 2, projectId: 1 },
                    issuer: 'https://us.posthog.com',
                },
            ],
            [
                'the callback parameter, not an encoded look-alike in the page fragment',
                '/#%26__posthog_toolbar%3Dx%2Ciss%3Ahttps%3A%2F%2Fevil.example&__posthog_toolbar=code:abc,client_id:xyz,team_id:2,project_id:1,iss:https%3A%2F%2Fus.posthog.com',
                {
                    code: 'abc',
                    clientId: 'xyz',
                    project: { teamId: 2, projectId: 1 },
                    issuer: 'https://us.posthog.com',
                },
            ],
            [
                'a literal percent sign in the page fragment',
                '/#100%&__posthog_toolbar=code:abc,client_id:xyz,team_id:2,project_id:1,iss:https%3A%2F%2Fus.posthog.com',
                {
                    code: 'abc',
                    clientId: 'xyz',
                    project: { teamId: 2, projectId: 1 },
                    issuer: 'https://us.posthog.com',
                },
            ],
            [
                'a non-numeric team id',
                '/#__posthog_toolbar=code:abc,client_id:xyz,team_id:@current,project_id:1',
                { code: 'abc', clientId: 'xyz', project: null, issuer: null },
            ],
            [
                'preceded by hash-based SPA route',
                '/#/login&__posthog_toolbar=code:abc,client_id:xyz',
                { code: 'abc', clientId: 'xyz', project: null, issuer: null },
            ],
            [
                'preceded by multiple hash params',
                '/#section1&tab=2&__posthog_toolbar=code:abc,client_id:xyz',
                { code: 'abc', clientId: 'xyz', project: null, issuer: null },
            ],
            [
                'coexists with __posthog= param',
                '/#__posthog=%7B%7D&__posthog_toolbar=code:abc,client_id:xyz',
                { code: 'abc', clientId: 'xyz', project: null, issuer: null },
            ],
            [
                'percent-encoded delimiters',
                '/#__posthog_toolbar=code%3Aabc%2Cclient_id%3Axyz',
                { code: 'abc', clientId: 'xyz', project: null, issuer: null },
            ],
        ])('extracts params for: %s', (_label, url, expected) => {
            window.history.pushState({}, '', url)
            expect(readToolbarAuthHash()).toEqual(expected)
        })
    })

    describe('cleanToolbarAuthHash', () => {
        let replaceStateSpy: jest.SpyInstance

        beforeEach(() => {
            replaceStateSpy = jest.spyOn(window.history, 'replaceState').mockImplementation(() => {})
        })

        afterEach(() => {
            replaceStateSpy.mockRestore()
            window.history.pushState({}, '', '/')
        })

        it.each([
            ['toolbar-only hash', '/#__posthog_toolbar=code:abc,client_id:xyz', '/'],
            [
                'preserves fragment before toolbar param',
                '/#section1&__posthog_toolbar=code:abc,client_id:xyz',
                '/#section1',
            ],
            ['hash-based SPA route (Angular-style)', '/#/login&__posthog_toolbar=code:abc,client_id:xyz', '/#/login'],
            [
                'hash-based SPA route with nested path',
                '/#/dashboard/settings&__posthog_toolbar=code:abc,client_id:xyz',
                '/#/dashboard/settings',
            ],
            [
                'multi-part fragment with toolbar at end',
                '/#/dashboard&tab=1&__posthog_toolbar=code:abc,client_id:xyz',
                '/#/dashboard&tab=1',
            ],
            [
                'toolbar param in the middle of other params',
                '/#section1&__posthog_toolbar=code:abc,client_id:xyz&other=value',
                '/#section1&other=value',
            ],
            [
                'duplicate toolbar params from re-authentication',
                '/#__posthog_toolbar=code:old,client_id:old&__posthog_toolbar=code:new,client_id:new',
                '/',
            ],
            [
                'duplicate toolbar with SPA route preserved',
                '/#/app&__posthog_toolbar=code:old,client_id:old&__posthog_toolbar=code:new,client_id:new',
                '/#/app',
            ],
            [
                'preserves __posthog= param (owned by posthog-js)',
                '/#__posthog=%7B%7D&__posthog_toolbar=code:abc,client_id:xyz',
                '/#__posthog={}',
            ],
            ['percent-encoded toolbar param', '/#__posthog_toolbar=code%3Aabc%2Cclient_id%3Axyz', '/'],
            ['page has query string and hash', '/#__posthog_toolbar=code:abc,client_id:xyz', '/'],
        ])('cleanup: %s', (_label, hash, expectedUrl) => {
            window.history.pushState({}, '', hash)
            cleanToolbarAuthHash()
            expect(replaceStateSpy).toHaveBeenCalledWith(null, '', expectedUrl)
        })

        it.each([
            ['no hash at all', '/'],
            ['unrelated hash', '/#some-other-hash'],
            ['__posthog= without toolbar', '/#__posthog=%7B%7D'],
            ['empty hash', '/#'],
        ])('does nothing for: %s', (_label, url) => {
            window.history.pushState({}, '', url)
            cleanToolbarAuthHash()
            expect(replaceStateSpy).not.toHaveBeenCalled()
        })

        it('cleans hash on unmount even if deferred timeout has not fired', () => {
            jest.useFakeTimers()
            window.history.pushState({}, '', '/#__posthog_toolbar=code:abc,client_id:xyz')

            const pkcePayload = JSON.stringify({ verifier: 'test-verifier', ts: Date.now() })
            localStorage.setItem(PKCE_STORAGE_KEY, pkcePayload)

            const logic = toolbarConfigLogic.build({ apiURL: 'http://localhost' })
            logic.mount()

            expect(replaceStateSpy).not.toHaveBeenCalled()
            logic.unmount()
            expect(replaceStateSpy).toHaveBeenCalledWith(null, '', '/')
            jest.useRealTimers()
        })

        it('double unmount is safe (idempotent cleanup)', () => {
            jest.useFakeTimers()
            window.history.pushState({}, '', '/#__posthog_toolbar=code:abc,client_id:xyz')

            const pkcePayload = JSON.stringify({ verifier: 'test-verifier', ts: Date.now() })
            localStorage.setItem(PKCE_STORAGE_KEY, pkcePayload)

            // Use a real replaceState so the URL actually changes after unmount
            replaceStateSpy.mockRestore()
            replaceStateSpy = jest.spyOn(window.history, 'replaceState')

            const logic = toolbarConfigLogic.build({ apiURL: 'http://localhost' })
            logic.mount()
            logic.unmount()

            expect(replaceStateSpy).toHaveBeenCalledTimes(1)

            // After first unmount the hash is gone. Second call is a no-op.
            replaceStateSpy.mockClear()
            cleanToolbarAuthHash()
            expect(replaceStateSpy).not.toHaveBeenCalled()
            jest.useRealTimers()
        })

        it('preserves page query string when cleaning hash', () => {
            // Simulate: https://example.com/page?q=search#__posthog_toolbar=code:abc,client_id:xyz
            window.history.pushState({}, '', '/page?q=search#__posthog_toolbar=code:abc,client_id:xyz')
            cleanToolbarAuthHash()
            expect(replaceStateSpy).toHaveBeenCalledWith(null, '', '/page?q=search')
        })
    })

    describe('apiHost validation', () => {
        it('prefers posthog.config.api_host over apiURL', () => {
            const logic = toolbarConfigLogic.build({
                apiURL: 'https://should-not-be-used.example.com',
                posthog: { config: { api_host: 'https://us.i.posthog.com' } } as any,
            } as any)
            logic.mount()
            expect(logic.values.apiHost).toBe('https://us.i.posthog.com')
        })

        it('falls back to apiURL when no posthog config', () => {
            const logic = toolbarConfigLogic.build({ apiURL: 'https://selfhosted.example.com' } as any)
            logic.mount()
            expect(logic.values.apiHost).toBe('https://selfhosted.example.com')
        })

        it('normalizes apiHost to not end with a slash', () => {
            const logic = toolbarConfigLogic.build({
                posthog: { config: { api_host: 'https://us.i.posthog.com/' } } as any,
            } as any)
            logic.mount()
            expect(logic.values.apiHost).toBe('https://us.i.posthog.com')
        })

        it('preserves the URL path for reverse-proxy deployments', () => {
            // Self-hosted customers routing PostHog through a reverse proxy at a
            // sub-path like /ingest rely on apiHost keeping that prefix — it gets
            // concatenated with /static/toolbar.css and /i/v1/logs.
            const logic = toolbarConfigLogic.build({ apiURL: 'https://proxy.example.com/ingest/' } as any)
            logic.mount()
            expect(logic.values.apiHost).toBe('https://proxy.example.com/ingest')
        })

        it('resolves a relative reverse-proxy api_host against the current origin', () => {
            // posthog-js commonly points api_host at a relative reverse-proxy path
            // like /ingest (Next.js/Vercel rewrites). The toolbar must keep that
            // prefix rather than reject it and fall back to the bare origin.
            const logic = toolbarConfigLogic.build({
                posthog: { config: { api_host: '/ingest' } } as any,
            } as any)
            logic.mount()
            expect(logic.values.apiHost).toBe(`${window.location.origin}/ingest`)
            expect(logic.values.apiHostResolution.source).toBe('posthog_api_host')
        })

        it.each([
            ['apiURL', { apiURL: '' }],
            ['api_host', { apiURL: '', posthog: { config: { api_host: '' } } as any }],
        ])('rejects dangerous schemes supplied via %s and falls back', (field, baseProps) => {
            const malicious = 'javascript:alert(1)//'
            const logic = toolbarConfigLogic.build({
                ...(baseProps as any),
                ...(field === 'apiURL'
                    ? { apiURL: malicious }
                    : { posthog: { config: { api_host: malicious } } as any }),
            })
            logic.mount()
            expect(logic.values.apiHost).toBe(window.location.origin)
            expect(logic.values.apiHostResolution.source).toBe('fallback_rejected')
        })

        it.each(['data:text/html,<script>alert(1)</script>', 'vbscript:msgbox'])(
            'rejects apiHost with dangerous scheme: %s',
            (maliciousHost) => {
                const logic = toolbarConfigLogic.build({
                    apiURL: maliciousHost,
                    posthog: { config: { api_host: maliciousHost } } as any,
                } as any)
                logic.mount()
                expect(logic.values.apiHost).toBe(window.location.origin)
            }
        )

        it('rejects apiHost with userinfo on either branch (visual spoof protection)', () => {
            const logic = toolbarConfigLogic.build({
                apiURL: 'https://us.posthog.com@evil.com',
                posthog: { config: { api_host: 'https://app.posthog.com@attacker.com' } } as any,
            } as any)
            logic.mount()
            expect(logic.values.apiHost).toBe(window.location.origin)
            expect(logic.values.apiHostResolution.source).toBe('fallback_rejected')
        })

        it('labels the fallback as "absent" when no candidate was supplied', () => {
            const logic = toolbarConfigLogic.build({} as any)
            logic.mount()
            expect(logic.values.apiHostResolution.source).toBe('fallback_absent')
        })
    })

    describe('canonicalizeApiHost', () => {
        it.each([
            // preserves path
            ['https://proxy.example.com/ingest', 'https://proxy.example.com/ingest'],
            ['https://proxy.example.com/ingest/', 'https://proxy.example.com/ingest'],
            ['https://us.i.posthog.com', 'https://us.i.posthog.com'],
            ['https://us.i.posthog.com/', 'https://us.i.posthog.com'],
            // relative reverse-proxy configs resolve against the current origin
            ['/ingest', `${window.location.origin}/ingest`],
            ['/ingest/', `${window.location.origin}/ingest`],
            // rejected
            ['javascript:alert(1)', null],
            ['https://user:pass@host/path', null],
            ['https://host@evil.com/path', null],
            ['//evil.com', null], // protocol-relative would hijack the origin
            ['/\\evil.com', null], // backslash protocol-relative
            // tab/newline/CR are stripped by the URL parser, turning these into
            // protocol-relative refs that would otherwise hijack the origin
            ['/\t/evil.com', null],
            ['/\n/evil.com', null],
            ['/\r/evil.com', null],
            ['', null],
            [undefined, null],
            ['not a url', null], // non-path garbage is not treated as relative
        ])('canonicalizeApiHost(%p) === %p', (input, expected) => {
            expect(canonicalizeApiHost(input as any)).toBe(expected)
        })
    })

    describe('toolbarUploadMedia uses uiHost, not apiHost', () => {
        // Regression: an attacker-crafted link with a legitimate uiHost but an
        // attacker-controlled apiURL must not receive the bearer token.
        it('POSTs to uiHost and never sends the bearer to the attacker host', async () => {
            const logic = toolbarConfigLogic.build({
                uiHost: 'https://us.posthog.com',
                apiURL: 'https://evil.example.com',
                accessToken: 'pha_secret',
                teamId: 2,
                projectId: 1,
                refreshToken: 'phr_secret',
                clientId: 'client',
            } as any)
            logic.mount()

            ;(global.fetch as jest.Mock).mockImplementation((url: string) => {
                if (url.endsWith('/toolbar_oauth/check')) {
                    return Promise.resolve({ ok: true, status: 200 })
                }
                return Promise.resolve({
                    ok: true,
                    status: 200,
                    json: () => Promise.resolve({ id: 'm1', image_location: 'https://cdn/x.png', name: 'x.png' }),
                } as any)
            })
            ;(global.fetch as jest.Mock).mockClear()

            const file = new File(['data'], 'x.png', { type: 'image/png' })
            await toolbarUploadMedia(file)

            const uploadCalls = (global.fetch as jest.Mock).mock.calls.filter(
                (c) => typeof c[0] === 'string' && c[0].includes('/uploaded_media/')
            )
            expect(uploadCalls).toHaveLength(1)
            expect(uploadCalls[0][0]).toBe('https://us.posthog.com/api/projects/1/uploaded_media/')

            // Strong regression guard: no fetch (auth or otherwise) may target attacker host.
            const callsToAttacker = (global.fetch as jest.Mock).mock.calls.filter(
                ([url]) => typeof url === 'string' && url.includes('evil.example.com')
            )
            expect(callsToAttacker).toHaveLength(0)
        })

        it('throws "Toolbar not authenticated" when no session exists, without firing tokenExpired', async () => {
            const logic = toolbarConfigLogic.build({ uiHost: 'https://us.posthog.com' } as any)
            logic.mount()
            ;(global.fetch as jest.Mock).mockClear()

            const file = new File(['data'], 'x.png', { type: 'image/png' })
            await expect(toolbarUploadMedia(file)).rejects.toThrow('Toolbar not authenticated')

            // Should not have attempted any fetch (we bailed before toolbarFetch).
            const uploadAttempts = (global.fetch as jest.Mock).mock.calls.filter(
                (c) => typeof c[0] === 'string' && c[0].includes('/uploaded_media/')
            )
            expect(uploadAttempts).toHaveLength(0)
        })
    })

    describe('hash-supplied prop type validation', () => {
        it.each([
            ['boolean true', true],
            ['number 1', 1],
            ['object', { foo: 'bar' }],
            ['array', ['a']],
            ['empty string', ''],
            ['null', null],
            ['undefined', undefined],
        ])('rejects non-string accessToken: %s', (_label, badToken) => {
            const logic = toolbarConfigLogic.build({
                uiHost: 'https://us.posthog.com',
                accessToken: badToken as any,
            } as any)
            logic.mount()
            expectLogic(logic).toMatchValues({ accessToken: null, isAuthenticated: false })
        })

        it('accepts string accessToken', () => {
            const logic = toolbarConfigLogic.build({
                uiHost: 'https://us.posthog.com',
                accessToken: 'pha_real',
                teamId: 2,
                projectId: 1,
            } as any)
            logic.mount()
            expectLogic(logic).toMatchValues({ accessToken: 'pha_real', isAuthenticated: true })
        })

        it.each([
            ['edit-experiment', 'edit-experiment'],
            ['add-action', 'add-action'],
            ['heatmaps', 'heatmaps'],
        ])('accepts valid userIntent: %s', (_label, intent) => {
            const logic = toolbarConfigLogic.build({
                uiHost: 'https://us.posthog.com',
                userIntent: intent as any,
            } as any)
            logic.mount()
            expectLogic(logic).toMatchValues({ userIntent: intent })
        })

        it.each([
            ['unknown string', 'totally-not-a-real-intent'],
            ['boolean', true],
            ['number', 1],
            ['empty', ''],
        ])('rejects invalid userIntent: %s', (_label, intent) => {
            const logic = toolbarConfigLogic.build({
                uiHost: 'https://us.posthog.com',
                userIntent: intent as any,
            } as any)
            logic.mount()
            expectLogic(logic).toMatchValues({ userIntent: null })
        })
    })

    describe('toolbarFetch use-as-provided origin pin', () => {
        beforeEach(() => {
            const logic = toolbarConfigLogic.build({
                uiHost: 'https://us.posthog.com',
                apiURL: 'https://us.posthog.com',
                accessToken: 'pha_token',
                teamId: 2,
                projectId: 1,
                refreshToken: 'phr_token',
                clientId: 'client',
            } as any)
            logic.mount()
            ;(global.fetch as jest.Mock).mockClear()
        })

        it('allows URLs whose origin matches uiHost', async () => {
            ;(global.fetch as jest.Mock).mockResolvedValueOnce({
                ok: true,
                status: 200,
                json: () => Promise.resolve({ results: [{ id: 1 }] }),
            } as any)
            const res = await toolbarFetch(
                'https://us.posthog.com/api/element/stats/?page=2',
                'GET',
                undefined,
                'use-as-provided'
            )
            expect(res.status).toBe(200)
            const sentUrl = (global.fetch as jest.Mock).mock.calls[0][0]
            expect(sentUrl).toBe('https://us.posthog.com/api/element/stats/?page=2')
        })

        it('rejects cross-origin URLs with status 400 and results: []', async () => {
            const res = await toolbarFetch('https://evil.example.com/leak', 'GET', undefined, 'use-as-provided')
            expect(res.status).toBe(400)
            const body = await res.json()
            expect(body.detail).toBe('origin_mismatch')
            expect(body.results).toEqual([])
            // No outgoing fetch happened
            expect((global.fetch as jest.Mock).mock.calls).toHaveLength(0)
        })

        it('rejects malformed URLs with status 400', async () => {
            const res = await toolbarFetch('not a url', 'GET', undefined, 'use-as-provided')
            expect(res.status).toBe(400)
            const body = await res.json()
            expect(body.detail).toBe('invalid_url')
            expect(body.results).toEqual([])
        })
    })
})
