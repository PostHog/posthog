import { ToolbarParams } from '~/types'

// Keep the real toolbar posthog-js instance (rendering depends on it) but spy on
// the exception capture helper so we can assert what does and doesn't get reported.
jest.mock('~/toolbar/shared/toolbarPosthogJS', () => ({
    ...jest.requireActual('~/toolbar/shared/toolbarPosthogJS'),
    captureToolbarException: jest.fn(),
}))

// Mock window and fetch
const mockFetch = jest.fn()

describe('Toolbar flag loading', () => {
    beforeEach(() => {
        // Assigned per-test: the MSW harness's beforeAll (src/mocks/jest.ts) replaces
        // global.fetch after module evaluation, so a module-level assignment is clobbered.
        global.fetch = mockFetch
        jest.clearAllMocks()
        mockFetch.mockClear()
        jest.resetModules()

        // Setup DOM
        document.body.innerHTML = ''

        // Mock window.ph_load_toolbar
        delete (window as any).ph_load_toolbar
    })

    it('should fetch feature flags when toolbarFlagsKey is present', async () => {
        // Import the module to register ph_load_toolbar
        await import('./index')

        const mockPostHog = {
            featureFlags: {
                overrideFeatureFlags: jest.fn(),
                reloadFeatureFlags: jest.fn(),
            },
        }

        const toolbarParams: ToolbarParams = {
            apiURL: 'http://localhost:8010',
            toolbarFlagsKey: 'test-key-123',
            token: 'test-token',
        }

        const mockFlags = {
            'flag-1': true,
            'flag-2': 'variant-a',
            'flag-3': false,
        }

        mockFetch.mockResolvedValueOnce({
            ok: true,
            json: async () => ({ featureFlags: mockFlags }),
        })

        // Call ph_load_toolbar
        await (window as any).ph_load_toolbar(toolbarParams, mockPostHog)

        // Verify fetch was called with correct URL
        expect(mockFetch).toHaveBeenCalledWith(
            'http://localhost:8010/api/user/get_toolbar_preloaded_flags?key=test-key-123',
            {
                credentials: 'include',
            }
        )

        // Verify flags were applied to posthog instance with correct format
        expect(mockPostHog.featureFlags.overrideFeatureFlags).toHaveBeenCalledWith({ flags: mockFlags })
    })

    it('should handle fetch errors gracefully', async () => {
        const consoleErrorSpy = jest.spyOn(console, 'error').mockImplementation()
        const consoleWarnSpy = jest.spyOn(console, 'warn').mockImplementation()

        await import('./index')

        const mockPostHog = {
            featureFlags: {
                overrideFeatureFlags: jest.fn(),
            },
        }

        const toolbarParams: ToolbarParams = {
            apiURL: 'http://localhost:8010',
            toolbarFlagsKey: 'test-key-123',
            token: 'test-token',
        }

        mockFetch.mockRejectedValueOnce(new Error('Network error'))

        // Should not throw
        await (window as any).ph_load_toolbar(toolbarParams, mockPostHog)

        // Should not have called overrideFeatureFlags
        expect(mockPostHog.featureFlags.overrideFeatureFlags).not.toHaveBeenCalled()

        consoleErrorSpy.mockRestore()
        consoleWarnSpy.mockRestore()
    })

    it('should handle non-ok responses gracefully', async () => {
        const consoleErrorSpy = jest.spyOn(console, 'error').mockImplementation()
        const consoleWarnSpy = jest.spyOn(console, 'warn').mockImplementation()

        await import('./index')

        const mockPostHog = {
            featureFlags: {
                overrideFeatureFlags: jest.fn(),
            },
        }

        const toolbarParams: ToolbarParams = {
            apiURL: 'http://localhost:8010',
            toolbarFlagsKey: 'test-key-123',
            token: 'test-token',
        }

        const error = { ok: false, statusText: 'Not Found' }
        mockFetch.mockResolvedValueOnce({
            json() {
                return Promise.resolve(error)
            },
        })

        await (window as any).ph_load_toolbar(toolbarParams, mockPostHog)

        expect(mockPostHog.featureFlags.overrideFeatureFlags).not.toHaveBeenCalled()

        consoleErrorSpy.mockRestore()
        consoleWarnSpy.mockRestore()
    })

    it.each([
        {
            name: 'transient network failure (fetch rejects)',
            setupMock: () => mockFetch.mockRejectedValueOnce(new TypeError('Failed to fetch')),
        },
        {
            name: 'unusable response body (null JSON)',
            setupMock: () => mockFetch.mockResolvedValueOnce({ json: async () => null }),
        },
        {
            name: 'non-JSON response body (proxy error page)',
            setupMock: () =>
                mockFetch.mockResolvedValueOnce({
                    json: async () => {
                        throw new SyntaxError('Unexpected token < in JSON')
                    },
                }),
        },
    ])('never reports preload failures to error tracking: $name', async ({ setupMock }) => {
        // Every failure mode of the flags preload is request-shaped (network, proxy,
        // malformed body) - it must be logged, never captured as an exception.
        const consoleErrorSpy = jest.spyOn(console, 'error').mockImplementation()
        const consoleWarnSpy = jest.spyOn(console, 'warn').mockImplementation()

        await import('./index')
        const { captureToolbarException } = await import('~/toolbar/shared/toolbarPosthogJS')

        const mockPostHog = {
            featureFlags: {
                overrideFeatureFlags: jest.fn(),
            },
        }

        const toolbarParams: ToolbarParams = {
            apiURL: 'http://localhost:8010',
            toolbarFlagsKey: 'test-key-123',
            token: 'test-token',
        }

        setupMock()

        await (window as any).ph_load_toolbar(toolbarParams, mockPostHog)

        expect(captureToolbarException).not.toHaveBeenCalled()
        expect(consoleWarnSpy.mock.calls.length + consoleErrorSpy.mock.calls.length).toBeGreaterThan(0)

        consoleErrorSpy.mockRestore()
        consoleWarnSpy.mockRestore()
    })

    it('should not fetch flags when toolbarFlagsKey is not present', async () => {
        await import('./index')

        const mockPostHog = {
            featureFlags: {
                overrideFeatureFlags: jest.fn(),
            },
        }

        const toolbarParams: ToolbarParams = {
            apiURL: 'http://localhost:8010',
            token: 'test-token',
            // No toolbarFlagsKey
        }

        await (window as any).ph_load_toolbar(toolbarParams, mockPostHog)

        // Should not have fetched flags
        expect(mockFetch).not.toHaveBeenCalled()
        expect(mockPostHog.featureFlags.overrideFeatureFlags).not.toHaveBeenCalled()
    })

    it.each([
        { launch: 'without a user to identify', params: {}, expectedReloads: 1 },
        { launch: 'with instrumentation but no distinct id', params: { instrument: true }, expectedReloads: 1 },
        // identify() changes the distinct id, and posthog-js then loads the flags for that user
        { launch: 'with a user to identify', params: { instrument: true, distinctId: 'user-1' }, expectedReloads: 0 },
    ])('loads the toolbar instance flags only when the toolbar mounts $launch', async ({ params, expectedReloads }) => {
        await import('./index')
        const { default: posthog } = await import('posthog-js')

        expect(posthog.init).toHaveBeenCalledWith(
            expect.any(String),
            expect.objectContaining({
                advanced_disable_feature_flags_on_first_load: true,
                remote_config_refresh_interval_ms: 0,
            }),
            'ph_toolbar_internal'
        )
        expect(posthog.reloadFeatureFlags).not.toHaveBeenCalled()

        await (window as any).ph_load_toolbar({ apiURL: 'http://localhost:8010', token: 'test-token', ...params })

        expect(posthog.reloadFeatureFlags).toHaveBeenCalledTimes(expectedReloads)
        expect(posthog.set_config).toHaveBeenCalledWith({ remote_config_refresh_interval_ms: 300000 })
    })

    it('mounts the floating toolbar as page-owned for any source in its params', async () => {
        const ToolbarApp = jest.fn(() => null)
        jest.doMock('~/toolbar/floating/components/ToolbarApp', () => ({ ToolbarApp }))
        await import('./index')
        // The module registry resets per test, so act has to come from the React copy the toolbar renders with
        const { act } = await import('react')

        await act(() =>
            (window as any).ph_load_toolbar({
                apiURL: 'http://localhost:8010',
                token: 'test-token',
                source: 'extension',
            })
        )

        expect(ToolbarApp).toHaveBeenCalledWith(expect.objectContaining({ source: undefined }), expect.anything())
    })

    it('is idempotent — a repeat ph_load_toolbar keeps the live toolbar instead of remounting it', async () => {
        // On an SPA, posthog-js calls ph_load_toolbar again on client-side route changes.
        // Remounting resets the Kea context out from under the mounted React tree, so the toolbar
        // the user is interacting with disappears (and a duplicate shadow root is stacked). A
        // repeat call must leave the existing instance untouched.
        await import('./index')

        const mockPostHog = {
            featureFlags: { overrideFeatureFlags: jest.fn(), reloadFeatureFlags: jest.fn() },
        }
        const toolbarParams: ToolbarParams = {
            apiURL: 'http://localhost:8010',
            token: 'test-token',
            // no toolbarFlagsKey → skips the flags preload, straight to mount
        }

        await (window as any).ph_load_toolbar(toolbarParams, mockPostHog)
        const container = document.body.firstElementChild
        const childCountAfterFirstLoad = document.body.childElementCount
        expect(container).toBeTruthy()

        await (window as any).ph_load_toolbar(toolbarParams, mockPostHog)
        // Nothing added, same node still first: the second call was a no-op, not a fresh mount
        // (which would append another container) or a teardown + remount (which would swap it).
        expect(document.body.childElementCount).toBe(childCountAfterFirstLoad)
        expect(document.body.firstElementChild).toBe(container)
    })

    it('dedupes overlapping ph_load_toolbar calls onto a single mount', async () => {
        // posthog-js can fire ph_load_toolbar calls that overlap (e.g. two SPA route changes in
        // quick succession). The mounted-state flag is only set at the end of the async mount, so
        // without an in-flight guard the second call races past the mounted check and mounts a
        // second toolbar. Here the flags preload provides the async gap the race needs.
        await import('./index')

        const mockPostHog = {
            featureFlags: { overrideFeatureFlags: jest.fn(), reloadFeatureFlags: jest.fn() },
        }
        const toolbarParams: ToolbarParams = {
            apiURL: 'http://localhost:8010',
            token: 'test-token',
            toolbarFlagsKey: 'test-key-123',
        }
        // Resolve every fetch (flags preload + uiHost reachability check) so the mount completes.
        mockFetch.mockResolvedValue({ ok: true, json: async () => ({ featureFlags: {} }) })

        const childCountBeforeLoad = document.body.childElementCount

        // Fire the second call before awaiting the first, so it arrives mid-mount.
        const first = (window as any).ph_load_toolbar(toolbarParams, mockPostHog)
        const second = (window as any).ph_load_toolbar(toolbarParams, mockPostHog)
        await Promise.all([first, second])

        // Exactly one container was appended: the two calls shared a single mount.
        expect(document.body.childElementCount - childCountBeforeLoad).toBe(1)
    })

    it('remounts a fresh toolbar when the host page has detached the old container', async () => {
        // The mounted check also requires the container to still be attached, so a stale loaded
        // flag — the host page ripped our node out of the DOM — must not turn a repeat call into a
        // no-op, or the toolbar would be gone for good. The repeat call should tear the stale
        // instance down and mount a fresh, attached one.
        await import('./index')

        const mockPostHog = {
            featureFlags: { overrideFeatureFlags: jest.fn(), reloadFeatureFlags: jest.fn() },
        }
        const toolbarParams: ToolbarParams = {
            apiURL: 'http://localhost:8010',
            token: 'test-token',
            // no toolbarFlagsKey → skips the flags preload, straight to mount
        }

        await (window as any).ph_load_toolbar(toolbarParams, mockPostHog)
        const firstContainer = document.body.firstElementChild
        expect(firstContainer).toBeTruthy()

        // The host page removes our node (e.g. an SPA wiping document.body on a route change).
        firstContainer?.remove()
        expect(document.body.firstElementChild).toBeNull()

        await (window as any).ph_load_toolbar(toolbarParams, mockPostHog)
        // Recovered: a fresh container is mounted — not a no-op that leaves the toolbar gone, and
        // a new node rather than the stale detached one.
        const recovered = document.body.firstElementChild
        expect(recovered).toBeTruthy()
        expect(recovered).not.toBe(firstContainer)
    })

    it('should still load toolbar even if flag fetching fails', async () => {
        // The failed flags fetch is reported through toolbarLogger's console.warn by design
        const consoleWarnSpy = jest.spyOn(console, 'warn').mockImplementation()

        await import('./index')

        const mockPostHog = {
            featureFlags: {
                overrideFeatureFlags: jest.fn(),
            },
        }

        const toolbarParams: ToolbarParams = {
            apiURL: 'http://localhost:8010',
            toolbarFlagsKey: 'test-key-123',
            token: 'test-token',
        }

        mockFetch.mockRejectedValueOnce(new Error('Network error'))

        // Should not throw - toolbar should still load
        await expect((window as any).ph_load_toolbar(toolbarParams, mockPostHog)).resolves.not.toThrow()

        // Verify toolbar container was created
        const container = document.querySelector('div')
        expect(container).toBeTruthy()

        consoleWarnSpy.mockRestore()
    })
})
