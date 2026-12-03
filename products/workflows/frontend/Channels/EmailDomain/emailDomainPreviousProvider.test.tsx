import { MOCK_DEFAULT_ORGANIZATION } from 'lib/api.mock'

import '@testing-library/jest-dom'

import { OrganizationMembershipLevel } from 'lib/constants'

import { useMocks } from '~/mocks/jest'
import type { MockResolverInfo } from '~/mocks/utils'
import { AccessControlLevel, AccessControlResourceType, AppContext } from '~/types'

jest.unmock('posthog-js')

const INGESTION_HOST = 'https://ingest.example.com'
const DOMAIN = 'mail.acme.com'
const EVENT = 'email previous provider selected'
const STATUS_POLL_MS = 10_000

type SentEvent = { event: string; properties: Record<string, any> }

describe('previous provider pick on the ready step', () => {
    const sentEvents: SentEvent[] = []
    let app: {
        rtl: typeof import('@testing-library/react/pure')
        Provider: typeof import('kea').Provider
        router: typeof import('kea-router').router
        urls: typeof import('scenes/urls').urls
        initKeaTests: typeof import('~/test/init').initKeaTests
        featureFlagLogic: typeof import('lib/logic/featureFlagLogic').featureFlagLogic
        backendModule: typeof import('./__mocks__/fakeEmailDomainBackend')
        EmailDomainScene: typeof import('./EmailDomainScene').EmailDomainScene
    }

    beforeAll(async () => {
        jest.resetModules()
        const posthog = (await import('posthog-js')).default
        posthog.init('phc_example', {
            api_host: INGESTION_HOST,
            persistence: 'memory',
            request_batching: false,
            disable_compression: true,
            advanced_disable_flags: true,
            autocapture: false,
            capture_pageview: false,
        })
        app = {
            rtl: await import('@testing-library/react/pure'),
            Provider: (await import('kea')).Provider,
            router: (await import('kea-router')).router,
            urls: (await import('scenes/urls')).urls,
            initKeaTests: (await import('~/test/init')).initKeaTests,
            featureFlagLogic: (await import('lib/logic/featureFlagLogic')).featureFlagLogic,
            backendModule: await import('./__mocks__/fakeEmailDomainBackend'),
            EmailDomainScene: (await import('./EmailDomainScene')).EmailDomainScene,
        }
    })

    let backend: InstanceType<typeof app.backendModule.FakeEmailDomainBackend>
    let senderId: number
    let appContextBefore: AppContext | undefined

    const grantWorkflowAccess = (level: AccessControlLevel): void => {
        window.POSTHOG_APP_CONTEXT = {
            ...appContextBefore,
            resource_access_control: {
                ...appContextBefore?.resource_access_control,
                [AccessControlResourceType.Workflow]: level,
            },
        } as AppContext
    }

    const useFakeBackend = (domainVerified: boolean): void => {
        backend = new app.backendModule.FakeEmailDomainBackend()
        senderId = backend.addSender({ email: `hello@${DOMAIN}` }).id
        if (domainVerified) {
            backend.verifyDomain(DOMAIN)
        } else {
            backend.publishRecords(DOMAIN)
        }
        const mocks = backend.mocks()
        useMocks({
            ...mocks,
            post: {
                ...mocks.post,
                [`${INGESTION_HOST}/e/`]: async ({ request }: MockResolverInfo) => {
                    sentEvents.push(...((await request.json()) as { batch: SentEvent[] }).batch)
                    return [200, { status: 1 }]
                },
            },
        })
    }

    beforeEach(() => {
        appContextBefore = window.POSTHOG_APP_CONTEXT
        grantWorkflowAccess(AccessControlLevel.Editor)
        sentEvents.length = 0
        useFakeBackend(true)
        app.initKeaTests()
        app.featureFlagLogic.mount()
    })

    afterEach(() => {
        jest.useRealTimers()
        app.rtl.cleanup()
        window.POSTHOG_APP_CONTEXT = appContextBefore
    })

    const openSetup = (): void => {
        app.router.actions.push(app.urls.workflowsEmailDomain(senderId))
        app.rtl.render(
            <app.Provider>
                <app.EmailDomainScene id={String(senderId)} />
            </app.Provider>
        )
    }

    const openReadyStep = async (): Promise<void> => {
        openSetup()
        await app.rtl.screen.findByText(/You can send from/)
    }

    const pick = async (provider: string): Promise<void> => {
        app.rtl.fireEvent.click(await app.rtl.screen.findByText(provider))
    }

    const picksSent = (): SentEvent['properties'][] =>
        sentEvents
            .filter((sent) => sent.event === EVENT)
            .map(({ properties: { provider, surface, import_offered } }) => ({ provider, surface, import_offered }))

    it('records each pick, and offers what the picked provider can import', async () => {
        const { fakeImportProvider } = app.backendModule
        backend.importProviders = [
            fakeImportProvider('resend', 'Resend'),
            fakeImportProvider('postmark', 'Postmark', ['suppressions']),
        ]
        await openReadyStep()

        await pick('Amazon SES')
        await pick('Mailgun')
        await pick('Postmark')
        await app.rtl.screen.findByText('Bring your suppressions from Postmark')
        await pick('Resend')
        await app.rtl.waitFor(() =>
            expect(picksSent()).toEqual([
                { provider: 'Amazon SES', surface: 'email_domain_ready', import_offered: false },
                { provider: 'Mailgun', surface: 'email_domain_ready', import_offered: false },
                { provider: 'Postmark', surface: 'email_domain_ready', import_offered: true },
                { provider: 'Resend', surface: 'email_domain_ready', import_offered: true },
            ])
        )

        const releaseRefresh = backend.hold('import_providers')
        await pick('Bring your suppressions and contacts from Resend')
        expect(await app.rtl.screen.findByText('Import from Resend')).toBeInTheDocument()

        await app.rtl.waitFor(() =>
            expect(
                sentEvents
                    .filter((sent) => sent.event === 'workflows import run')
                    .map(({ properties: { source, stage, entry_point } }) => ({ source, stage, entry_point }))
            ).toEqual([{ source: 'resend', stage: 'selected', entry_point: 'email-domain' }])
        )

        app.rtl.fireEvent.click(app.rtl.screen.getByLabelText('close'))
        await pick('Postmark')
        await pick('Resend')
        releaseRefresh()
        await app.rtl.waitFor(() =>
            expect(picksSent().slice(4)).toEqual([
                { provider: 'Postmark', surface: 'email_domain_ready', import_offered: true },
                { provider: 'Resend', surface: 'email_domain_ready', import_offered: true },
            ])
        )
    })

    it('waits for the import list before recording a pick made while it loads', async () => {
        const { fakeImportProvider } = app.backendModule
        backend.importProviders = [fakeImportProvider('resend', 'Resend')]
        const releaseProviders = backend.hold('import_providers')
        await openReadyStep()

        await pick('Resend')
        await pick('Amazon SES')
        await pick('Resend')
        releaseProviders()
        await app.rtl.screen.findByText('Bring your suppressions and contacts from Resend')
        await app.rtl.waitFor(() =>
            expect(picksSent()).toEqual([
                { provider: 'Resend', surface: 'email_domain_ready', import_offered: false },
                { provider: 'Amazon SES', surface: 'email_domain_ready', import_offered: false },
                { provider: 'Resend', surface: 'email_domain_ready', import_offered: true },
            ])
        )
    })

    it('records a pick made while the import list loads when the person leaves before it arrives', async () => {
        backend.importProviders = [app.backendModule.fakeImportProvider('resend', 'Resend')]
        backend.hold('import_providers')
        await openReadyStep()

        await pick('Resend')
        app.rtl.cleanup()
        await app.rtl.waitFor(() =>
            expect(picksSent()).toEqual([{ provider: 'Resend', surface: 'email_domain_ready', import_offered: false }])
        )
    })

    it('records a pick made while the import list loads when the list fails', async () => {
        backend.importProviders = [app.backendModule.fakeImportProvider('resend', 'Resend')]
        backend.fail('import_providers', { status: 503, body: { detail: 'Service unavailable' } })
        const releaseProviders = backend.hold('import_providers')
        await openReadyStep()

        await pick('Resend')
        releaseProviders()
        await app.rtl.waitFor(() =>
            expect(picksSent()).toEqual([{ provider: 'Resend', surface: 'email_domain_ready', import_offered: false }])
        )
    })

    it('retries the import list once when it fails while the card is open', async () => {
        backend.importProviders = [app.backendModule.fakeImportProvider('resend', 'Resend')]
        backend.failOnce('import_providers', { status: 503, body: { detail: 'Service unavailable' } })
        const releaseProviders = backend.hold('import_providers')
        await openReadyStep()

        await pick('Resend')
        releaseProviders()
        await app.rtl.waitFor(() =>
            expect(picksSent()).toEqual([{ provider: 'Resend', surface: 'email_domain_ready', import_offered: false }])
        )
        await app.rtl.screen.findByText('Bring your suppressions and contacts from Resend')
        expect(picksSent()).toHaveLength(1)
    })

    it('offers Customer.io only to organization admins, as the import window does', async () => {
        backend.importProviders = [app.backendModule.fakeImportProvider('customerio', 'Customer.io')]
        app.initKeaTests(true, undefined, undefined, {
            ...MOCK_DEFAULT_ORGANIZATION,
            membership_level: OrganizationMembershipLevel.Member,
        })
        app.featureFlagLogic.mount()
        await openReadyStep()

        await pick('Customer.io')
        await app.rtl.waitFor(() =>
            expect(picksSent()).toEqual([
                { provider: 'Customer.io', surface: 'email_domain_ready', import_offered: false },
            ])
        )
        expect(app.rtl.screen.queryByText(/^Bring your/)).toBeNull()
    })

    it('offers no import to someone who can only view workflows', async () => {
        backend.importProviders = [app.backendModule.fakeImportProvider('resend', 'Resend')]
        grantWorkflowAccess(AccessControlLevel.Viewer)
        await openReadyStep()

        await pick('Resend')
        await app.rtl.waitFor(() =>
            expect(picksSent()).toEqual([{ provider: 'Resend', surface: 'email_domain_ready', import_offered: false }])
        )
        expect(app.rtl.screen.queryByText(/^Bring your/)).toBeNull()
    })

    it('loads the import list again on the ready step when it failed while DNS was checked', async () => {
        jest.useFakeTimers()
        useFakeBackend(false)
        backend.importProviders = [app.backendModule.fakeImportProvider('resend', 'Resend')]
        backend.failOnce('import_providers', { status: 503, body: { detail: 'Service unavailable' } })
        openSetup()
        await app.rtl.screen.findByText('Checking your settings…')
        await app.rtl.waitFor(() => expect(backend.requestsTo('import_providers')).toHaveLength(1))
        await app.rtl.act(() => jest.advanceTimersByTimeAsync(0))

        backend.verifyDomain(DOMAIN)
        await app.rtl.act(() => jest.advanceTimersByTimeAsync(STATUS_POLL_MS))
        await app.rtl.screen.findByText(/You can send from/)
        jest.useRealTimers()

        await pick('Resend')
        await app.rtl.screen.findByText('Bring your suppressions and contacts from Resend')
        await app.rtl.waitFor(() =>
            expect(picksSent()).toEqual([{ provider: 'Resend', surface: 'email_domain_ready', import_offered: true }])
        )
    })
})
