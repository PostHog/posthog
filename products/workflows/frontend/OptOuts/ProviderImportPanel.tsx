import clsx from 'clsx'
import { useActions, useValues } from 'kea'
import { Form } from 'kea-forms'
import type { ReactNode } from 'react'

import { IconCheckCircle, IconInfo } from '@posthog/icons'
import {
    LemonBanner,
    LemonButton,
    LemonCheckbox,
    LemonInput,
    LemonSelect,
    LemonTag,
    Link,
    Spinner,
    Tooltip,
} from '@posthog/lemon-ui'

import { TZLabel } from 'lib/components/TZLabel'
import { integrationsLogic } from 'lib/integrations/integrationsLogic'
import { LemonField } from 'lib/lemon-ui/LemonField'

import type { ImportProviderOptionApi, ProviderImportRunApi } from 'products/messaging/frontend/generated/api.schemas'

import { ImportedDomainDnsRecords } from './ImportedDomainDnsRecords'
import { DOMAIN_SETUP_STEP } from './importedDomainRecords'
import { ImportedDomainsDnsActions } from './ImportedDomainsDnsActions'
import { ImportNextActions, ImportSetupNextStep } from './ImportNextActions'
import { joinWithAnd, providerImportLogic } from './providerImportLogic'
import { ProviderImportRunProgress } from './ProviderImportRunProgress'

// The first sentence fits on a line or two, so the key field and Start button stay in view. The rest goes in a tooltip.
function splitDescription(description: string): { summary: string; detail: string } {
    const end = description.search(/\.\s/)
    if (end === -1) {
        return { summary: description, detail: '' }
    }
    return { summary: description.slice(0, end + 1), detail: description.slice(end + 2).trim() }
}

function ImportStepPicker({ provider }: { provider: ImportProviderOptionApi }): JSX.Element {
    const { selectedImportSteps, unmetStepNeeds, hasPushChannel } = useValues(providerImportLogic)
    const { toggleImportStep } = useActions(providerImportLogic)
    const { integrations } = useValues(integrationsLogic)
    // Unknown until the integrations load, so the warning doesn't flash for a project that has a sender.
    const hasVerifiedSender =
        integrations === null ||
        integrations.some((integration) => integration.kind === 'email' && integration.config?.verified === true)

    return (
        <div className="space-y-2">
            <label className="LemonLabel">What to import</label>
            {provider.steps.map((step) => {
                const { summary, detail } = splitDescription(step.description)
                const unmet = unmetStepNeeds[step.key]
                return (
                    <div key={step.key}>
                        <div className="flex items-center gap-2">
                            <LemonCheckbox
                                checked={selectedImportSteps.includes(step.key)}
                                onChange={() => toggleImportStep(step.key)}
                                label={step.label}
                                data-attr={`${provider.key}-import-step-${step.key}`}
                            />
                            {step.counts_as_events && (
                                <Tooltip title="Each person or device this step adds or updates counts as one event on your bill.">
                                    <LemonTag
                                        type="caution"
                                        data-attr={`${provider.key}-import-step-${step.key}-billed`}
                                    >
                                        Billed as events
                                    </LemonTag>
                                </Tooltip>
                            )}
                        </div>
                        <div className="text-xs text-secondary ml-6">
                            {summary}
                            {detail && (
                                <Tooltip title={detail}>
                                    <span
                                        tabIndex={0}
                                        aria-label={detail}
                                        className="ml-1 inline-flex align-text-bottom"
                                    >
                                        <IconInfo className="text-sm text-muted" />
                                    </span>
                                </Tooltip>
                            )}
                        </div>
                        {unmet && (
                            <div
                                className="text-xs text-warning ml-6"
                                data-attr={`${provider.key}-import-step-${step.key}-needs`}
                            >
                                Also select {joinWithAnd(unmet)}, or this step can't run.
                            </div>
                        )}
                        {step.key === 'push_devices' && !hasPushChannel && (
                            <div
                                className="text-xs text-warning ml-6"
                                data-attr={`${provider.key}-import-step-${step.key}-no-channel`}
                            >
                                PostHog has no push channel, so no devices will be imported. In Workflows, open Channels
                                and add the same Firebase project or Apple push key you use in {provider.label}.
                            </div>
                        )}
                        {step.key === 'transactional' && !hasVerifiedSender && (
                            <div
                                className="text-xs text-warning ml-6"
                                data-attr={`${provider.key}-import-step-${step.key}-no-sender`}
                            >
                                PostHog has no verified email sender, so transactional messages won't be imported. Add
                                and verify a sending domain first.
                            </div>
                        )}
                    </div>
                )
            })}
        </div>
    )
}

function DomainSetupCheckBanner({ provider }: { provider: ImportProviderOptionApi }): JSX.Element | null {
    const { domainSetupCheck, domainSetupCheckError, isDomainSetupSelected } = useValues(providerImportLogic)

    if (isDomainSetupSelected && domainSetupCheckError) {
        return (
            <div data-attr={`${provider.key}-import-domain-check-throttled`}>
                <LemonBanner type="warning" className="text-sm">
                    {domainSetupCheckError} You can still start the import.
                </LemonBanner>
            </div>
        )
    }
    if (!isDomainSetupSelected || !domainSetupCheck) {
        return null
    }
    const { fits, wont_fit, unverified_slots_left, unverified_limit, checked_all } = domainSetupCheck
    const total = fits.length + wont_fit.length
    const domainCount = (count: number): string => `${count} sending ${count === 1 ? 'domain' : 'domains'}`
    const room = `Your organization can have ${unverified_limit} domains waiting for verification at a time, and has room for ${unverified_slots_left} more.`
    // A domain another project in the organization already has joins it, so it needs no room.
    const alreadyInOrganization =
        fits.length > unverified_slots_left ? " Domains another project already has don't need room." : ''

    return (
        <div data-attr={`${provider.key}-import-domain-check`} className="space-y-2">
            {!checked_all ? (
                <LemonBanner type="info" className="text-sm">
                    {provider.label} took too long to list every domain, so the domains below may not be all of them.
                    The import still checks each one.
                </LemonBanner>
            ) : null}
            {wont_fit.length === 0 ? (
                <LemonBanner type="info" className="text-sm">
                    {total === 0
                        ? `No sending domains to add. ${provider.label} has no verified domains that this project doesn't have yet.`
                        : `Adds ${domainCount(total)}. ${room}${alreadyInOrganization}`}
                </LemonBanner>
            ) : (
                <LemonBanner type="warning" className="text-sm">
                    <p className="m-0">
                        {fits.length === 0
                            ? `Adds none of your ${domainCount(total)}. `
                            : `Adds ${fits.length} of your ${domainCount(total)}. `}
                        {room}
                        {alreadyInOrganization} You can still start the import.
                    </p>
                    <p className="m-0 mt-1">Add these later, once a domain verifies:</p>
                    <ul className="m-0 pl-5 list-disc">
                        {wont_fit.map((domain) => (
                            <li key={domain}>{domain}</li>
                        ))}
                    </ul>
                </LemonBanner>
            )}
        </div>
    )
}

function ImportSettingsPicker({ provider }: { provider: ImportProviderOptionApi }): JSX.Element | null {
    const { importSettings } = useValues(providerImportLogic)
    const { setImportSetting } = useActions(providerImportLogic)

    if (!provider.settings?.length) {
        return null
    }
    return (
        <div className="space-y-3">
            {provider.settings.map((setting) => (
                <div key={setting.key} className="space-y-1">
                    <label className="LemonLabel">{setting.label}</label>
                    <LemonSelect
                        fullWidth
                        placeholder="Choose one"
                        value={importSettings[setting.key] ?? null}
                        onChange={(value) => value && setImportSetting(setting.key, value)}
                        options={setting.choices.map((choice) => ({ value: choice.value, label: choice.label }))}
                        data-attr={`${provider.key}-import-setting-${setting.key}`}
                    />
                    <div className="text-xs text-secondary">{setting.help}</div>
                </div>
            ))}
        </div>
    )
}

function ImportRunResult({
    run,
    provider,
    setupNextStep,
}: {
    run: ProviderImportRunApi
    provider: ImportProviderOptionApi
    setupNextStep?: ImportSetupNextStep
}): JSX.Element {
    const { closeImportModal } = useActions(providerImportLogic)
    const { importedDomainSenders } = useValues(providerImportLogic)

    return (
        <div className="space-y-3">
            {run.status === 'completed' ? (
                <LemonBanner type="success" icon={<IconCheckCircle className="LemonBanner__icon hidden @md:!block" />}>
                    <span className="font-semibold">Import finished</span>
                </LemonBanner>
            ) : (
                <LemonBanner type="error">
                    Some steps failed. Run the import again to retry them. Data that already imported isn't duplicated.
                </LemonBanner>
            )}
            <ImportNextActions provider={provider} setupNextStep={setupNextStep} />
            {!provider.retains_credentials && (
                <div className="text-sm text-secondary" data-attr={`${provider.key}-import-key-deleted`}>
                    PostHog deleted your {keyNoun(provider)} when the import ended.
                </div>
            )}
            <ProviderImportRunProgress
                run={run}
                onOpenLink={closeImportModal}
                renderStepExtra={(step) => (step.key === DOMAIN_SETUP_STEP ? <ImportedDomainsDnsActions /> : null)}
                renderItemExtra={(step, item) => {
                    const sender =
                        step.key === DOMAIN_SETUP_STEP
                            ? importedDomainSenders.find(({ domain }) => domain === item.label)
                            : undefined
                    return sender ? <ImportedDomainDnsRecords integrationId={sender.integrationId} /> : null
                }}
            />
            {run.finished_at && (
                <div className="flex items-center justify-between text-sm">
                    <span>Finished</span>
                    <TZLabel time={run.finished_at} />
                </div>
            )}
            {provider.next_steps.length > 0 && (
                <div className="space-y-2 pt-2" data-attr={`${provider.key}-import-next-steps`}>
                    <label className="LemonLabel">Before you switch over</label>
                    <ol className="m-0 pl-5 flex flex-col gap-1.5 text-sm list-decimal">
                        {provider.next_steps.map((step) => (
                            <li key={step}>{step}</li>
                        ))}
                    </ol>
                </div>
            )}
        </div>
    )
}

// Some tools call their key a token, so the field's prompts use the tool's own word.
function keyNoun(provider: ImportProviderOptionApi): 'token' | 'API key' {
    return /token/i.test(provider.api_key_label) ? 'token' : 'API key'
}

// Catches a value copied with extra characters before Start sends it to the tool.
// The hint waits for `length` characters, because a shorter value is usually still being typed.
const API_KEY_FORMATS: Record<string, { pattern: RegExp; length: number; hint: string }> = {
    braze: {
        length: 36,
        pattern: /^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$/i,
        hint: "This doesn't look like a Braze REST API key, which has 36 characters in five groups. Check that you copied the key itself, not its name or the REST endpoint.",
    },
    postmark: {
        length: 36,
        pattern: /^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$/i,
        hint: "This doesn't look like a Postmark token, which has 36 characters in five groups, like 1b2c3d4e-0000-0000-0000-123456789abc. Check that you copied the whole token and nothing else.",
    },
    mailchimp: {
        length: 36,
        pattern: /^[0-9a-f]{32}-[a-z]{2,4}[0-9]{1,3}$/i,
        hint: "This doesn't look like a Mailchimp API key, which has 32 letters and numbers, then a dash and your data center, such as -us21. Check that you copied the whole key and nothing else.",
    },
}

function ApiKeyFormatHint({ provider }: { provider: ImportProviderOptionApi }): JSX.Element | null {
    const { importForm } = useValues(providerImportLogic)
    const format = API_KEY_FORMATS[provider.key]
    const value = importForm.api_key.trim()
    if (!format || value.length < format.length || format.pattern.test(value)) {
        return null
    }
    return (
        <div className="text-xs text-warning mt-1" data-attr={`${provider.key}-api-key-format-hint`}>
            {format.hint}
        </div>
    )
}

function ApiKeyHelp({ provider }: { provider: ImportProviderOptionApi }): JSX.Element | null {
    if (!provider.api_key_help && !provider.api_key_url) {
        return null
    }
    return (
        <div className="text-xs text-muted-alt mt-2">
            {provider.api_key_help}{' '}
            {provider.api_key_url && (
                <Link to={provider.api_key_url} target="_blank">
                    {keyNoun(provider) === 'token' ? 'Create a token' : 'Create a key'}
                </Link>
            )}
        </div>
    )
}

function ImportStartButton({
    provider,
    hasStoredKey,
}: {
    provider: ImportProviderOptionApi
    hasStoredKey: boolean
}): JSX.Element {
    const { importForm, latestImportRun, cannotStartImportReason, startedImportRunLoading } =
        useValues(providerImportLogic)
    const { submitImportForm, startImport } = useActions(providerImportLogic)

    if (hasStoredKey) {
        return (
            <LemonButton
                type="primary"
                onClick={() => startImport({ apiKey: null })}
                loading={startedImportRunLoading}
                disabledReason={cannotStartImportReason}
                data-attr={`${provider.key}-import-run-again`}
            >
                {latestImportRun ? 'Run again' : 'Start import'}
            </LemonButton>
        )
    }
    return (
        <LemonButton
            type="primary"
            onClick={submitImportForm}
            loading={startedImportRunLoading}
            disabledReason={!importForm.api_key.trim() ? `Enter your ${keyNoun(provider)}` : cannotStartImportReason}
            data-attr={`${provider.key}-import-start`}
        >
            Start import
        </LemonButton>
    )
}

// The negative offsets cancel the window's padding, so the pinned bar meets the window's edges.
const PINNED_BAR_CLASSES = 'sticky -bottom-4 -mx-4 -mb-4 border-t bg-surface-primary px-4 pt-3 pb-4'

function ImportForm({
    provider,
    storedKeyField,
    beforeForm,
    apiKeyPlaceholder,
    pinActions,
    setupNextStep,
}: {
    provider: ImportProviderOptionApi
    storedKeyField?: ReactNode
    beforeForm?: ReactNode
    apiKeyPlaceholder?: string
    pinActions: boolean
    setupNextStep?: ImportSetupNextStep
}): JSX.Element {
    const { importError, latestImportRun, showImportAgainForm } = useValues(providerImportLogic)
    const { setShowImportAgainForm } = useActions(providerImportLogic)

    return (
        <div className="space-y-4">
            {latestImportRun && provider.retains_credentials ? (
                <ImportRunResult run={latestImportRun} provider={provider} setupNextStep={setupNextStep} />
            ) : (
                beforeForm
            )}

            {showImportAgainForm && (
                <div className="text-sm text-secondary">
                    Importing again adds what's new. Anything you changed or deleted in PostHog since the last import
                    stays as it is.
                </div>
            )}

            <ImportSettingsPicker provider={provider} />

            <ImportStepPicker provider={provider} />

            {provider.not_imported && <div className="text-xs text-secondary">{provider.not_imported}</div>}

            <div className={clsx(pinActions ? ['space-y-3', PINNED_BAR_CLASSES] : 'space-y-4')}>
                {storedKeyField ?? (
                    <Form logic={providerImportLogic} formKey="importForm" enableFormOnSubmit>
                        <LemonField name="api_key" label={provider.api_key_label}>
                            <LemonInput
                                placeholder={apiKeyPlaceholder ?? `Enter your ${keyNoun(provider)}`}
                                type="password"
                                data-attr={`${provider.key}-api-key`}
                                autoComplete="off"
                            />
                        </LemonField>
                        <ApiKeyFormatHint provider={provider} />
                        <ApiKeyHelp provider={provider} />
                    </Form>
                )}

                <DomainSetupCheckBanner provider={provider} />

                {importError && (
                    <LemonBanner type="error" className="text-sm">
                        {importError}
                    </LemonBanner>
                )}

                <div className="flex flex-wrap justify-end gap-2">
                    {showImportAgainForm && (
                        <LemonButton type="secondary" onClick={() => setShowImportAgainForm(false)}>
                            Back to results
                        </LemonButton>
                    )}
                    <ImportStartButton provider={provider} hasStoredKey={!!storedKeyField} />
                </div>
            </div>
        </div>
    )
}

export function ProviderImportPanel({
    provider,
    storedKeyField,
    beforeForm,
    apiKeyPlaceholder,
    pinActions = false,
    setupNextStep,
}: {
    provider: ImportProviderOptionApi
    /** Shown instead of the key field when the provider already has a stored key. */
    storedKeyField?: ReactNode
    beforeForm?: ReactNode
    apiKeyPlaceholder?: string
    /** Keeps the key field and Start button in view while the window scrolls. Only for a panel that fills the window. */
    pinActions?: boolean
    setupNextStep?: ImportSetupNextStep
}): JSX.Element {
    const { importRuns, importRunsLoading, latestImportRun, isImportRunActive, showImportAgainForm } =
        useValues(providerImportLogic)
    const { setShowImportAgainForm, loadImportRuns } = useActions(providerImportLogic)

    if (importRuns === null && importRunsLoading) {
        return (
            <div className="flex justify-center py-8">
                <Spinner className="text-3xl" />
            </div>
        )
    }

    // Without the history, the form could hide a running import and start a second one.
    if (importRuns === null) {
        return (
            <LemonBanner type="error" action={{ children: 'Try again', onClick: loadImportRuns }}>
                Couldn't load your earlier imports.
            </LemonBanner>
        )
    }

    if (latestImportRun && isImportRunActive) {
        return (
            <div className="space-y-4">
                <LemonBanner type="info">
                    The import runs in the background. You can close this window and come back to check on it.
                </LemonBanner>
                <ProviderImportRunProgress run={latestImportRun} />
            </div>
        )
    }

    // A provider without a stored key needs the key typed again, so the result gets the whole window first.
    if (latestImportRun && !provider.retains_credentials && !showImportAgainForm) {
        return (
            <div className="space-y-4">
                <ImportRunResult run={latestImportRun} provider={provider} setupNextStep={setupNextStep} />
                <div className={clsx('flex justify-end', pinActions && PINNED_BAR_CLASSES)}>
                    <LemonButton
                        type="secondary"
                        onClick={() => setShowImportAgainForm(true)}
                        data-attr={`${provider.key}-import-again`}
                    >
                        Import again
                    </LemonButton>
                </div>
            </div>
        )
    }

    return (
        <ImportForm
            provider={provider}
            storedKeyField={storedKeyField}
            beforeForm={beforeForm}
            apiKeyPlaceholder={apiKeyPlaceholder}
            pinActions={pinActions}
            setupNextStep={setupNextStep}
        />
    )
}
