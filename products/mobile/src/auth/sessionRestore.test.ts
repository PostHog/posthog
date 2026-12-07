import * as SecureStore from 'expo-secure-store'
import { AppState } from 'react-native'
import { accountKey } from './accountKey'
import { installAuthProvider, refreshAccessToken, useAuthStore } from './authStore'
import {
    forgetAccountSlot,
    getSessionIdentity,
    loadAccounts,
    loadTokens,
    saveRefreshedTokens,
    setSessionTokens,
} from './tokens'

jest.mock('@react-native-async-storage/async-storage', () =>
    require('@react-native-async-storage/async-storage/jest/async-storage-mock')
)
const mockSecureItems = new Map<string, string>()
const mockFailingDeletes = new Set<string>()
jest.mock('expo-secure-store', () => ({
    getItemAsync: async (key: string) => mockSecureItems.get(key) ?? null,
    setItemAsync: async (key: string, value: string) => {
        mockSecureItems.set(key, value)
    },
    deleteItemAsync: async (key: string) => {
        if (mockFailingDeletes.has(key)) {
            throw new Error('Keychain unavailable')
        }
        mockSecureItems.delete(key)
    },
}))
jest.mock('expo-crypto', () => ({
    CryptoDigestAlgorithm: { SHA256: 'SHA-256' },
    digestStringAsync: async (_algorithm: string, value: string) => Buffer.from(value).toString('hex'),
}))

const tokens = {
    kind: 'oauth' as const,
    accessToken: 'example-access',
    refreshToken: 'example-refresh',
    expiresAt: 0,
    grantedScopes: null,
    requestedScopes: null,
}
const host = 'https://current.example.com'

function json(body: unknown): Response {
    return new Response(JSON.stringify(body), { status: 200, headers: { 'Content-Type': 'application/json' } })
}

function envelope(owner: { host: string; userUuid: string }, accessToken: string): string {
    return JSON.stringify({
        version: 1,
        identity: { host: owner.host, clientId: 'example-client', method: 'oauth', userUuid: owner.userUuid },
        tokens: { ...tokens, accessToken },
    })
}

describe('stored session identity', () => {
    beforeEach(() => {
        mockSecureItems.clear()
        mockFailingDeletes.clear()
    })

    test('rejects credentials without a stored destination', async () => {
        await SecureStore.setItemAsync('posthog_mobile_session', JSON.stringify(tokens))
        expect(await loadTokens()).toBeNull()
    })

    test('moves the session of the single-account app into its account slot', async () => {
        const owner = { host, userUuid: 'legacy-user' }
        await SecureStore.setItemAsync('posthog_mobile_session', envelope(owner, 'legacy-access'))

        expect(await loadTokens()).toMatchObject({ accessToken: 'legacy-access' })

        const key = await accountKey(host, 'legacy-user')
        expect(getSessionIdentity()).toMatchObject(owner)
        expect(await SecureStore.getItemAsync('posthog_mobile_session')).toBeNull()
        expect(JSON.parse((await SecureStore.getItemAsync('posthog_mobile_accounts')) ?? '{}')).toMatchObject({
            version: 1,
            active: key,
            keys: [key],
        })
        setSessionTokens(null)
        expect(await loadTokens()).toMatchObject({ accessToken: 'legacy-access' })
    })

    test('a legacy item whose deletion failed never replaces the slot it moved into', async () => {
        const owner = { host, userUuid: 'legacy-user' }
        await SecureStore.setItemAsync('posthog_mobile_session', envelope(owner, 'legacy-access'))
        mockFailingDeletes.add('posthog_mobile_session')
        expect(await loadTokens()).toMatchObject({ accessToken: 'legacy-access' })

        // A refresh rotated the slot's pair, and the next launch still finds the legacy item.
        const key = await accountKey(host, 'legacy-user')
        await SecureStore.setItemAsync(`posthog_mobile_session.${key}`, envelope(owner, 'rotated-access'))
        mockFailingDeletes.clear()
        setSessionTokens(null)

        expect(await loadTokens()).toMatchObject({ accessToken: 'rotated-access' })
        expect(await SecureStore.getItemAsync('posthog_mobile_session')).toBeNull()
    })

    test('a legacy session is imported once, and a new legacy sign-in can still migrate', async () => {
        const owner = { host, userUuid: 'legacy-user' }
        const key = await accountKey(host, owner.userUuid)
        const legacyKey = 'posthog_mobile_session'
        await SecureStore.setItemAsync(legacyKey, envelope(owner, 'legacy-access'))
        const remove = jest.spyOn(SecureStore, 'deleteItemAsync').mockRejectedValueOnce(new Error('Try again'))
        try {
            expect(await loadTokens()).toMatchObject({ accessToken: 'legacy-access' })
            expect(await forgetAccountSlot(key)).toBe('removed')
            expect(await loadTokens()).toBeNull()

            await SecureStore.setItemAsync(legacyKey, envelope(owner, 'new-legacy-access'))
            expect(await loadTokens()).toMatchObject({ accessToken: 'new-legacy-access' })
        } finally {
            remove.mockRestore()
        }
    })

    test.each([
        {
            name: 'that names another account is deleted and leaves the index',
            content: envelope({ host: 'https://other.example.com', userUuid: 'slot-owner' }, 'misplaced-access'),
            kept: false,
        },
        {
            name: 'that a later app version wrote stays, but is not activated',
            content: JSON.stringify({ version: 2, sealed: 'example-sealed-session' }),
            kept: true,
        },
    ])('a slot $name', async ({ content, kept }) => {
        const key = await accountKey(host, 'slot-owner')
        await SecureStore.setItemAsync(`posthog_mobile_session.${key}`, content)
        await SecureStore.setItemAsync(
            'posthog_mobile_accounts',
            JSON.stringify({ version: 1, active: key, keys: [key] })
        )

        expect(await loadAccounts()).toMatchObject({ active: null, keys: kept ? [key] : [], complete: !kept })

        expect(getSessionIdentity()).toBeNull()
        expect(await SecureStore.getItemAsync(`posthog_mobile_session.${key}`)).toBe(kept ? content : null)
        expect(JSON.parse((await SecureStore.getItemAsync('posthog_mobile_accounts')) ?? '{}')).toMatchObject({
            active: kept ? key : null,
            keys: kept ? [key] : [],
        })
    })

    test('a refresh never overwrites a slot that a newer sign-in replaced', async () => {
        const owner = { host, userUuid: 'slot-owner' }
        const key = await accountKey(host, 'slot-owner')
        const newer = envelope(owner, 'newer-access')
        await SecureStore.setItemAsync(
            `posthog_mobile_session.${key}`,
            newer.replace('"example-refresh"', '"newer-refresh"')
        )

        const saved = await saveRefreshedTokens({
            key,
            owner: { ...owner, clientId: 'example-client', method: 'oauth' },
            used: 'example-refresh',
            tokens: { ...tokens, accessToken: 'rotated-access', refreshToken: 'rotated-refresh' },
        })

        expect(saved).toBe('gone')
        expect(JSON.parse((await SecureStore.getItemAsync(`posthog_mobile_session.${key}`)) ?? '{}')).toMatchObject({
            tokens: { accessToken: 'newer-access', refreshToken: 'newer-refresh' },
        })
    })

    test('restores a valid session before a stalled refresh and allows a later refresh to recover', async () => {
        jest.useFakeTimers()
        const previousState = AppState.currentState
        AppState.currentState = 'active'
        try {
            let stalledSignal: AbortSignal | null | undefined
            let stall = true
            const requests: string[] = []
            globalThis.fetch = jest.fn(async (url: string, init?: RequestInit) => {
                requests.push(url)
                if (url.endsWith('/oauth/token')) {
                    if (stall) {
                        stall = false
                        stalledSignal = init?.signal
                        return Object.assign(json({}), { json: () => new Promise<never>(() => undefined) })
                    }
                    return json({
                        access_token: 'example-rotated-access',
                        refresh_token: 'example-rotated-refresh',
                        expires_in: 3600,
                    })
                }
                return json({
                    id: 1,
                    uuid: 'current-user',
                    distinct_id: 'current-user',
                    email: 'current@example.com',
                    first_name: '',
                    last_name: '',
                    team: null,
                    organization: null,
                    organizations: [],
                })
            }) as unknown as typeof fetch
            const key = await accountKey(host, 'current-user')
            await SecureStore.setItemAsync(
                `posthog_mobile_session.${key}`,
                JSON.stringify({
                    version: 1,
                    identity: { host, clientId: 'example-client', method: 'oauth', userUuid: 'current-user' },
                    tokens: { ...tokens, expiresAt: Date.now() + 10 * 60_000 },
                })
            )
            await SecureStore.setItemAsync(
                'posthog_mobile_accounts',
                JSON.stringify({ version: 1, active: key, keys: [key] })
            )
            useAuthStore.setState({
                status: 'loading',
                signedIn: false,
                host: 'https://previous.example.com',
                clientId: 'previous-client',
                method: 'oauth',
                user: {
                    uuid: 'previous-user',
                    distinctId: 'previous-user',
                    email: 'previous@example.com',
                    name: 'Previous',
                },
                projectId: 9,
                projects: [
                    {
                        id: 9,
                        name: 'Previous project',
                        organizationId: 'previous-org',
                        organizationName: 'Previous organization',
                    },
                ],
            })
            setSessionTokens(null)
            installAuthProvider()
            const restoring = useAuthStore.getState().restore()
            await jest.advanceTimersByTimeAsync(0)
            await restoring
            expect(useAuthStore.getState().status).toBe('signed_in')
            expect(stalledSignal?.aborted).toBe(false)
            await jest.advanceTimersByTimeAsync(20_000)
            expect(stalledSignal?.aborted).toBe(true)
            expect(useAuthStore.getState()).toMatchObject({ status: 'signed_in', signedIn: true })
            expect(await loadTokens()).toMatchObject({ accessToken: 'example-access', refreshToken: 'example-refresh' })
            expect(requests).toEqual([`${host}/api/users/@me/`, `${host}/oauth/token`])
            expect(useAuthStore.getState()).toMatchObject({
                host,
                clientId: 'example-client',
                user: { uuid: 'current-user' },
                projectId: null,
                projects: [],
            })
            await expect(refreshAccessToken()).resolves.toBe('example-rotated-access')
            expect(requests.filter((url) => url.endsWith('/oauth/token'))).toHaveLength(2)
            const slot = `posthog_mobile_session.${key}`
            expect(JSON.parse((await SecureStore.getItemAsync(slot)) ?? '{}')).toMatchObject({
                identity: { host, userUuid: 'current-user' },
                tokens: { accessToken: 'example-rotated-access' },
            })
        } finally {
            AppState.currentState = previousState
            jest.useRealTimers()
        }
    })
})
