import { Meta, StoryFn } from '@storybook/react'
import { useActions } from 'kea'
import { useEffect } from 'react'

import { useStorybookMocks } from '~/mocks/browser'

import type { EmailDomainStatusApi } from 'products/integrations/frontend/generated/api.schemas'
import type { ProviderImportRunApi } from 'products/messaging/frontend/generated/api.schemas'

import type { OptOutSyncConfigResponse } from './customerIOImportLogic'
import { providerImportLogic } from './providerImportLogic'
import { ProviderImportModal } from './ProviderImportModal'
import type { ImportEntryPoint } from './providerImportOrder'

const syncConfigEndpoint = '/api/environments/:team_id/messaging_categories/optout_sync_config/'
const importRunsEndpoint = '/api/projects/:team_id/messaging_provider_imports/'
const importProvidersEndpoint = '/api/projects/:team_id/messaging_provider_imports/providers/'

const importProviders = [
    {
        key: 'customerio',
        label: 'Customer.io',
        retains_credentials: true,
        api_key_label: 'Customer.io App API Key',
        api_key_help:
            'You can generate an App API key in Customer.io under Settings → Account Settings → API Credentials.',
        api_key_url: null,
        settings: [],
        not_imported: '',
        next_steps: [],
        steps: [
            {
                key: 'categories',
                label: 'Subscription topics',
                description: 'Creates a message category for each Customer.io subscription topic.',
            },
            {
                key: 'suppressions',
                label: 'Suppressed addresses',
                description:
                    "Adds the addresses that Customer.io's email provider bounced, marked as invalid, or got a spam report for to the suppression list.",
            },
            {
                key: 'opt_outs',
                label: 'Global unsubscribes',
                description:
                    'Opts people who unsubscribed from all Customer.io messages out of all marketing messages.',
            },
        ],
    },
]

function mockSyncConfig(
    config: OptOutSyncConfigResponse,
    importRuns: ProviderImportRunApi[] = [],
    providers: typeof importProviders = importProviders
): Record<string, any> {
    return {
        get: {
            [syncConfigEndpoint]: config,
            [importRunsEndpoint]: importRuns,
            [importProvidersEndpoint]: providers,
        },
    }
}

const emptySyncConfig: OptOutSyncConfigResponse = {
    app_integration_id: null,
    app_import_result: null,
    csv_import_result: null,
    webhook_enabled: false,
    has_webhook_secret: false,
    track_enabled: false,
    has_track_credentials: false,
}

const step1FailedConfig: OptOutSyncConfigResponse = {
    ...emptySyncConfig,
    app_import_result: {
        status: 'failed',
        imported_at: '2026-04-13T10:00:00Z',
        error: 'Invalid API key. Please check your credentials and try again.',
    },
}

const step1CompletedConfig: OptOutSyncConfigResponse = {
    ...emptySyncConfig,
    app_integration_id: 1,
    app_import_result: {
        status: 'completed',
        imported_at: '2026-04-13T10:00:00Z',
        categories_created: 6,
        globally_unsubscribed_count: 1234,
        suppressions_imported: 2045,
    },
}

const bothStepsCompletedConfig: OptOutSyncConfigResponse = {
    ...step1CompletedConfig,
    csv_import_result: {
        status: 'completed',
        imported_at: '2026-04-13T11:00:00Z',
        total_rows: 5000,
        users_with_optouts: 3200,
        users_skipped: 1800,
        parse_errors: 3,
    },
}

const step2FailedConfig: OptOutSyncConfigResponse = {
    ...step1CompletedConfig,
    csv_import_result: {
        status: 'failed',
        imported_at: '2026-04-13T11:00:00Z',
        error: 'No categories found. Please run API import first.',
    },
}

const meta: Meta = {
    title: 'Products/Workflows/CustomerIOImportModal',
    component: ProviderImportModal,
    parameters: {
        layout: 'fullscreen',
        viewMode: 'story',
    },
}
export default meta

type StoryProps = {
    syncConfig: OptOutSyncConfigResponse
    importRuns?: ProviderImportRunApi[]
    providers?: typeof importProviders
    entryPoint?: ImportEntryPoint
}

const Template: StoryFn<StoryProps> = ({ syncConfig, importRuns, providers, entryPoint }) => {
    useStorybookMocks(mockSyncConfig(syncConfig, importRuns, providers))
    const { openImportModal } = useActions(providerImportLogic)

    useEffect(() => {
        openImportModal(null, entryPoint)
    }, [openImportModal, entryPoint])

    return <ProviderImportModal />
}

const otherTool = (key: string, label: string, stepLabels: string[]): (typeof importProviders)[number] => ({
    ...importProviders[0],
    key,
    label,
    retains_credentials: false,
    steps: stepLabels.map((stepLabel, index) => ({ key: `step_${index}`, label: stepLabel, description: '' })),
})

export const ProviderPicker: StoryFn<StoryProps> = Template.bind({})
ProviderPicker.args = {
    syncConfig: emptySyncConfig,
    providers: [
        otherTool('sendgrid', 'SendGrid', [
            'Unsubscribe groups',
            'Bounces',
            'Global unsubscribes',
            'Templates',
            'Lists',
        ]),
        ...importProviders,
        otherTool('resend', 'Resend', ['Topics', 'Suppression list', 'Contacts', 'Templates', 'Automations']),
        otherTool('mailgun', 'Mailgun', ['Bounces', 'Unsubscribes']),
        otherTool('postmark', 'Postmark', ['Suppressions', 'Templates', 'Webhooks']),
    ],
}
ProviderPicker.parameters = {
    testOptions: { waitForSelector: '[data-attr="import-provider-resend"]', snapshotBrowsers: [] },
}

export const CustomerIOWithAutomations: StoryFn<StoryProps> = Template.bind({})
CustomerIOWithAutomations.args = { syncConfig: emptySyncConfig, entryPoint: 'workflows' }
CustomerIOWithAutomations.parameters = {
    testOptions: { waitForSelector: '[data-attr="import-provider-customerio-automations"]', snapshotBrowsers: [] },
}

export const BothStepsNotCompleted: StoryFn<StoryProps> = Template.bind({})
BothStepsNotCompleted.args = { syncConfig: emptySyncConfig }
BothStepsNotCompleted.parameters = { testOptions: { waitForSelector: '.LemonCollapse' } }

export const Step1FailedInvalidKey: StoryFn<StoryProps> = Template.bind({})
Step1FailedInvalidKey.args = { syncConfig: step1FailedConfig }
Step1FailedInvalidKey.parameters = { testOptions: { waitForSelector: '.LemonCollapse' } }

export const Step1Completed: StoryFn<StoryProps> = Template.bind({})
Step1Completed.args = { syncConfig: step1CompletedConfig }
Step1Completed.parameters = { testOptions: { waitForSelector: '.LemonCollapse' } }

export const Step1CompletedButKeyDeleted: StoryFn<StoryProps> = Template.bind({})
Step1CompletedButKeyDeleted.args = {
    syncConfig: {
        ...step1CompletedConfig,
        app_integration_id: null,
    },
}
Step1CompletedButKeyDeleted.parameters = { testOptions: { waitForSelector: '.LemonCollapse' } }

export const BothStepsCompleted: StoryFn<StoryProps> = Template.bind({})
BothStepsCompleted.args = { syncConfig: bothStepsCompletedConfig }
BothStepsCompleted.parameters = { testOptions: { waitForSelector: '.LemonCollapse' } }

export const Step2Failed: StoryFn<StoryProps> = Template.bind({})
Step2Failed.args = { syncConfig: step2FailedConfig }
Step2Failed.parameters = { testOptions: { waitForSelector: '.LemonCollapse' } }

const allStepsCompletedConfig: OptOutSyncConfigResponse = {
    ...bothStepsCompletedConfig,
    webhook_enabled: true,
    has_webhook_secret: true,
}

const webhookDisabledConfig: OptOutSyncConfigResponse = {
    ...bothStepsCompletedConfig,
    webhook_enabled: false,
    has_webhook_secret: true,
}

export const Step3WebhookNotConfigured: StoryFn<StoryProps> = Template.bind({})
Step3WebhookNotConfigured.args = { syncConfig: bothStepsCompletedConfig }
Step3WebhookNotConfigured.parameters = { testOptions: { waitForSelector: '.LemonCollapse' } }

export const Step3WebhookEnabled: StoryFn<StoryProps> = Template.bind({})
Step3WebhookEnabled.args = { syncConfig: allStepsCompletedConfig }
Step3WebhookEnabled.parameters = { testOptions: { waitForSelector: '.LemonCollapse' } }

export const Step3WebhookDisabled: StoryFn<StoryProps> = Template.bind({})
Step3WebhookDisabled.args = { syncConfig: webhookDisabledConfig }
Step3WebhookDisabled.parameters = { testOptions: { waitForSelector: '.LemonCollapse' } }

const step4NotConfiguredConfig: OptOutSyncConfigResponse = {
    ...allStepsCompletedConfig,
    track_enabled: false,
    has_track_credentials: false,
}

const step4EnabledConfig: OptOutSyncConfigResponse = {
    ...allStepsCompletedConfig,
    track_enabled: true,
    has_track_credentials: true,
}

const step4DisabledConfig: OptOutSyncConfigResponse = {
    ...allStepsCompletedConfig,
    track_enabled: false,
    has_track_credentials: true,
}

export const Step4TrackNotConfigured: StoryFn<StoryProps> = Template.bind({})
Step4TrackNotConfigured.args = { syncConfig: step4NotConfiguredConfig }
Step4TrackNotConfigured.parameters = { testOptions: { waitForSelector: '.LemonCollapse' } }

export const Step4TrackEnabled: StoryFn<StoryProps> = Template.bind({})
Step4TrackEnabled.args = { syncConfig: step4EnabledConfig }
Step4TrackEnabled.parameters = { testOptions: { waitForSelector: '.LemonCollapse' } }

export const Step4TrackDisabled: StoryFn<StoryProps> = Template.bind({})
Step4TrackDisabled.args = { syncConfig: step4DisabledConfig }
Step4TrackDisabled.parameters = { testOptions: { waitForSelector: '.LemonCollapse' } }

export const AllStepsCompleted: StoryFn<StoryProps> = Template.bind({})
AllStepsCompleted.args = { syncConfig: step4EnabledConfig }
AllStepsCompleted.parameters = { testOptions: { waitForSelector: '.LemonCollapse' } }

const storedKeyConfig: OptOutSyncConfigResponse = { ...emptySyncConfig, app_integration_id: 1 }

const importRun = (
    status: ProviderImportRunApi['status'],
    steps: ProviderImportRunApi['steps']
): ProviderImportRunApi => ({
    id: 'run-1',
    provider: 'customerio',
    status,
    steps,
    created_at: '2026-04-13T10:00:00Z',
    started_at: '2026-04-13T10:00:02Z',
    finished_at: status === 'completed' || status === 'failed' ? '2026-04-13T10:06:00Z' : null,
    settings: {},
})

export const ImportRunning: StoryFn<StoryProps> = Template.bind({})
ImportRunning.args = {
    syncConfig: storedKeyConfig,
    importRuns: [
        importRun('running', [
            {
                key: 'categories',
                label: 'Subscription topics',
                status: 'completed',
                processed: 6,
                imported: 6,
                warnings: [],
                last_error: null,
                counts: [],
                items: [],
                warnings_omitted: 0,
                items_omitted: 0,
                total: null,
                seconds_left: null,
                skipped: false,
            },
            {
                key: 'suppressions',
                label: 'Suppressed addresses',
                status: 'running',
                processed: 12000,
                imported: 11874,
                warnings: [],
                last_error: 'Customer.io returned HTTP 503.',
                counts: [],
                items: [],
                warnings_omitted: 0,
                items_omitted: 0,
                total: null,
                seconds_left: null,
                skipped: false,
            },
            {
                key: 'opt_outs',
                label: 'Global unsubscribes',
                status: 'pending',
                processed: 0,
                imported: 0,
                warnings: [],
                last_error: null,
                counts: [],
                items: [],
                warnings_omitted: 0,
                items_omitted: 0,
                total: null,
                seconds_left: null,
                skipped: false,
            },
        ]),
    ],
}
ImportRunning.parameters = {
    testOptions: {
        waitForLoadersToDisappear: false,
        waitForSelector: '[data-attr="customerio-import-run-progress"]',
    },
}

export const ImportStepFailed: StoryFn<StoryProps> = Template.bind({})
ImportStepFailed.args = {
    syncConfig: storedKeyConfig,
    importRuns: [
        importRun('failed', [
            {
                key: 'suppressions',
                label: 'Suppressed addresses',
                status: 'completed',
                processed: 2505,
                imported: 2505,
                warnings: [],
                last_error: null,
                counts: [],
                items: [],
                warnings_omitted: 0,
                items_omitted: 0,
                total: null,
                seconds_left: null,
                skipped: false,
            },
            {
                key: 'opt_outs',
                label: 'Global unsubscribes',
                status: 'failed',
                processed: 1000,
                imported: 1000,
                warnings: [],
                last_error: 'Customer.io returned HTTP 503.',
                counts: [],
                items: [],
                warnings_omitted: 0,
                items_omitted: 0,
                total: null,
                seconds_left: null,
                skipped: false,
            },
        ]),
    ],
}
ImportStepFailed.parameters = {
    mockDate: '2026-04-13 10:30:00',
    testOptions: { waitForSelector: '[data-attr="customerio-import-run-progress"]' },
}

const resendProvider = {
    key: 'resend',
    label: 'Resend',
    retains_credentials: false,
    api_key_label: 'Resend API key',
    api_key_help:
        'Resend has no read-only keys, so this needs a key with full access. PostHog only reads from your account, deletes the key as soon as the import ends, and asks for it again next time.',
    api_key_url: 'https://resend.com/api-keys',
    settings: [],
    not_imported: 'API keys, webhooks, send history and stats stay in Resend.',
    next_steps: [
        'Add each sending domain in PostHog and publish its DNS records.',
        'Open each template with notes and fix what they mention, then send yourself a test.',
    ],
    steps: [
        {
            key: 'suppressions',
            label: 'Suppression list',
            description: 'Adds every address on your Resend suppression list to your PostHog suppression list.',
        },
        { key: 'templates', label: 'Templates', description: 'Copies each template into your PostHog library.' },
    ],
}

const domainStatusEndpoint = '/api/projects/:team_id/integrations/:id/email/status/'

const pendingDomainStatus: EmailDomainStatusApi = {
    status: 'pending',
    verified: false,
    checked_at: '2026-04-13T10:30:00Z',
    steps: [],
    records: [
        {
            kind: 'verification',
            hostname: '_amazonses.example.com',
            type: 'TXT',
            value: 'example-verification-token',
            priority: null,
            status: 'pending',
        },
        {
            kind: 'dkim',
            hostname: 'token1._domainkey.example.com',
            type: 'CNAME',
            value: 'token1.dkim.amazonses.com',
            priority: null,
            status: 'found',
        },
        {
            kind: 'mail_from_mx',
            hostname: 'feedback.example.com',
            type: 'MX',
            value: 'feedback-smtp.us-east-1.amazonses.com',
            priority: 10,
            status: 'pending',
        },
    ],
}

const ResendTemplate: StoryFn<StoryProps> = ({ importRuns }) => {
    useStorybookMocks({
        get: {
            [syncConfigEndpoint]: emptySyncConfig,
            [importRunsEndpoint]: importRuns ?? [],
            [importProvidersEndpoint]: [...importProviders, resendProvider],
            [domainStatusEndpoint]: (req) =>
                req.params.id === '102'
                    ? [200, { ...pendingDomainStatus, status: 'verified', verified: true, records: [] }]
                    : [200, pendingDomainStatus],
        },
    })
    const { openImportModal } = useActions(providerImportLogic)

    useEffect(() => {
        openImportModal('resend')
    }, [openImportModal])

    return <ProviderImportModal />
}

export const ResendForm: StoryFn<StoryProps> = ResendTemplate.bind({})
ResendForm.args = { syncConfig: emptySyncConfig }
ResendForm.parameters = { testOptions: { waitForSelector: '[data-attr="resend-api-key"]', snapshotBrowsers: [] } }

export const ResendFinishedWithNotes: StoryFn<StoryProps> = ResendTemplate.bind({})
ResendFinishedWithNotes.args = {
    syncConfig: emptySyncConfig,
    importRuns: [
        {
            ...importRun('completed', [
                {
                    key: 'suppressions',
                    label: 'Suppression list',
                    status: 'completed',
                    processed: 6,
                    imported: 5,
                    warnings: [],
                    last_error: null,
                    counts: [
                        { key: 'bounced', label: 'Hard bounces, which block all email', value: 2 },
                        {
                            key: 'complained',
                            label: 'Spam complaints, which block marketing email only. Resend blocks all email to them.',
                            value: 1,
                        },
                    ],
                    items: [],
                    warnings_omitted: 0,
                    items_omitted: 0,
                    total: null,
                    seconds_left: null,
                    skipped: false,
                },
                {
                    key: 'templates',
                    label: 'Templates',
                    status: 'completed',
                    processed: 2,
                    imported: 1,
                    warnings: [],
                    last_error: null,
                    counts: [{ key: 'needs_review', label: 'New templates to review', value: 1 }],
                    items: [
                        {
                            label: 'Welcome email',
                            status: 'created',
                            url: '/workflows/library/templates/1',
                            notes: [
                                "Resend fills FIRST_NAME from the contact. PostHog doesn't, so pass them when you send.",
                            ],
                        },
                        {
                            label: 'Receipt',
                            status: 'skipped',
                            url: null,
                            notes: ['A template with the key receipt exists.'],
                        },
                    ],
                    warnings_omitted: 0,
                    items_omitted: 0,
                    total: null,
                    seconds_left: null,
                    skipped: false,
                },
            ]),
            provider: 'resend',
        },
    ],
}
ResendFinishedWithNotes.parameters = {
    mockDate: '2026-04-13 10:30:00',
    testOptions: { waitForSelector: '[data-attr="resend-import-next-steps"]', snapshotBrowsers: [] },
}

export const ResendFinishedWithSkippedStep: StoryFn<StoryProps> = ResendTemplate.bind({})
ResendFinishedWithSkippedStep.args = {
    syncConfig: emptySyncConfig,
    importRuns: [
        {
            ...importRun('completed', [
                {
                    key: 'suppressions',
                    label: 'Suppression list',
                    status: 'completed',
                    processed: 3,
                    imported: 3,
                    warnings: [],
                    last_error: null,
                    counts: [],
                    items: [],
                    warnings_omitted: 0,
                    items_omitted: 0,
                    total: null,
                    seconds_left: null,
                    skipped: false,
                },
                {
                    key: 'templates',
                    label: 'Templates',
                    status: 'completed',
                    processed: 0,
                    imported: 0,
                    warnings: ["Skipped, because this key can't read templates. Give it access, then import again."],
                    last_error: null,
                    counts: [],
                    items: [],
                    warnings_omitted: 0,
                    items_omitted: 0,
                    total: null,
                    seconds_left: null,
                    skipped: true,
                },
            ]),
            provider: 'resend',
        },
    ],
}
ResendFinishedWithSkippedStep.parameters = {
    mockDate: '2026-04-13 10:30:00',
    testOptions: { waitForSelector: '[data-attr="resend-import-run-progress"]', snapshotBrowsers: [] },
}

export const ResendFinishedWithSendingDomains: StoryFn<StoryProps> = ResendTemplate.bind({})
ResendFinishedWithSendingDomains.args = {
    syncConfig: emptySyncConfig,
    importRuns: [
        {
            ...importRun('completed', [
                {
                    key: 'domain_setup',
                    label: 'Add sending domains',
                    status: 'completed',
                    processed: 2,
                    imported: 2,
                    warnings: [],
                    last_error: null,
                    counts: [{ key: 'created', label: 'Added to PostHog', value: 2 }],
                    items: [
                        {
                            label: 'example.com',
                            status: 'created',
                            url: '/workflows/channels/email/101',
                            notes: ['Publish the DNS records below so PostHog can verify this domain.'],
                        },
                        {
                            label: 'mail.example.org',
                            status: 'created',
                            url: '/workflows/channels/email/102',
                            notes: ['Publish the DNS records below so PostHog can verify this domain.'],
                        },
                    ],
                    warnings_omitted: 0,
                    items_omitted: 0,
                    total: null,
                    seconds_left: null,
                    skipped: false,
                },
            ]),
            provider: 'resend',
        },
    ],
}
ResendFinishedWithSendingDomains.parameters = {
    mockDate: '2026-04-13 10:30:00',
    testOptions: { waitForSelector: '[data-attr="imported-domain-records"] table', snapshotBrowsers: [] },
}
