import { useActions, useValues } from 'kea'
import { Form } from 'kea-forms'
import { ReactNode } from 'react'

import { IconChevronLeft, IconInfo, IconSend } from '@posthog/icons'
import { LemonInput, LemonTextArea, Link } from '@posthog/lemon-ui'

import api from 'lib/api'
import { IntegrationChoice } from 'lib/components/CyclotronJob/integrations/IntegrationChoice'
import { ImageSize } from 'lib/components/ImageSize/ImageSize'
import { UsageLimitPaywall } from 'lib/components/PayGateMini/UsageLimitPaywall'
import { ProjectTimezoneHint } from 'lib/components/ScheduledRunStatus'
import { TZLabel } from 'lib/components/TZLabel'
import { UserActivityIndicator } from 'lib/components/UserActivityIndicator/UserActivityIndicator'
import { usersLemonSelectOptions } from 'lib/components/UserSelectItem'
import { dayjs } from 'lib/dayjs'
import { useFeatureFlag } from 'lib/hooks/useFeatureFlag'
import { useIntegrationManagementRestriction } from 'lib/integrations/integrationPermissions'
import { integrationsLogic } from 'lib/integrations/integrationsLogic'
import { SlackChannelPicker, SlackNotConfiguredBanner } from 'lib/integrations/SlackIntegrationHelpers'
import { LemonBanner } from 'lib/lemon-ui/LemonBanner'
import { LemonButton } from 'lib/lemon-ui/LemonButton'
import { LemonField } from 'lib/lemon-ui/LemonField'
import { LemonInputSelect } from 'lib/lemon-ui/LemonInputSelect/LemonInputSelect'
import { LemonLabel } from 'lib/lemon-ui/LemonLabel/LemonLabel'
import { LemonModal } from 'lib/lemon-ui/LemonModal'
import { LemonSegmentedButton } from 'lib/lemon-ui/LemonSegmentedButton'
import { LemonSelect } from 'lib/lemon-ui/LemonSelect'
import { LemonSkeleton } from 'lib/lemon-ui/LemonSkeleton'
import { LemonSwitch } from 'lib/lemon-ui/LemonSwitch'
import { Spinner } from 'lib/lemon-ui/Spinner/Spinner'
import { preflightLogic } from 'lib/logic/preflightLogic'
import { maxGlobalLogic } from 'scenes/max/maxGlobalLogic'
import { organizationLogic } from 'scenes/organizationLogic'
import { AIConsentPopoverWrapper } from 'scenes/settings/organization/AIConsentPopoverWrapper'
import { teamLogic } from 'scenes/teamLogic'
import { urls } from 'scenes/urls'
import { userLogic } from 'scenes/userLogic'

import { membersLogic } from '~/models/membersLogic'
import { SubscriptionFreeTierLimit } from '~/queries/schema/schema-general'
import { AvailableFeature, DashboardType, InsightShortId, SubscriptionResourceTypes } from '~/types'

import type { SubscriptionDeliveryApi } from 'products/subscriptions/frontend/generated/api.schemas'

import { AiPromptFields, AiPromptSubscriptionIntroduction } from '../AiPromptFields'
import { InsightSelector } from '../InsightSelector'
import { getNextDeliveryDate } from '../nextDeliveryDate'
import { subscriptionCountLogic } from '../subscriptionCountLogic'
import { SubscriptionDayPicker } from '../SubscriptionDayPicker'
import { subscriptionLogic } from '../subscriptionLogic'
import { subscriptionsLogic } from '../subscriptionsLogic'
import { SubscriptionTimePicker } from '../SubscriptionTimePicker'
import {
    bysetposOptions,
    frequencyOptionsPlural,
    frequencyOptionsSingular,
    getAiSubscriptionGate,
    integrationHasFilesWrite,
    intervalOptions,
    monthlyWeekdayOptions,
    shouldShowDayPicker,
    targetTypeOptions,
    WEEKDAYS,
    weekdayOptions,
    isFreeTierCreateAtLimit,
} from '../utils'

// Shown wherever AI subscriptions are gated off (org hasn't approved AI data
// processing). Mirrors the backend gate in `_ai_create_gate_reason`, which 403s
// the create regardless — so the form must block before submit, not after.
const AI_NOT_ALLOWED_REASON = 'Enable AI data processing in your Organization settings to use AI subscriptions.'

function AiConsentGateMessage(): JSX.Element {
    return (
        <>
            {AI_NOT_ALLOWED_REASON}{' '}
            <Link to={urls.settings('organization-details', 'organization-ai-consent')}>Manage AI data processing</Link>
        </>
    )
}

function LastDeliveryStatus({
    lastDelivery,
    loading,
    failed,
    timezone,
}: {
    lastDelivery: SubscriptionDeliveryApi | null
    loading: boolean
    failed: boolean
    timezone: string
}): JSX.Element {
    if (loading) {
        return <LemonSkeleton className="w-32 h-4 inline-block" />
    }
    if (failed) {
        return <>Last run unavailable</>
    }
    if (!lastDelivery) {
        return <>No deliveries yet</>
    }
    return (
        <>
            Last run:{' '}
            <TZLabel
                time={lastDelivery.finished_at ?? lastDelivery.created_at}
                displayTimezone={timezone}
                formatDate="ddd, MMM D"
                formatTime="h:mm A"
                timestampStyle="absolute"
            />{' '}
            <ProjectTimezoneHint />
        </>
    )
}

interface EditSubscriptionProps {
    id: number
    insightShortId?: InsightShortId
    dashboard?: DashboardType | null
    onCancel: () => void
    onDelete: () => void
}

export function SubscriptionCreationGate({
    onCancel,
    children,
}: {
    onCancel: () => void
    children: ReactNode
}): JSX.Element {
    const { hasAvailableFeature } = useValues(userLogic)
    const { subscriptionCount, subscriptionCountLoading } = useValues(subscriptionCountLogic)

    if (hasAvailableFeature(AvailableFeature.SUBSCRIPTIONS)) {
        return <>{children}</>
    }

    // Wait for the count before deciding form-vs-paywall, otherwise the form flashes during the
    // in-flight fetch and is yanked away once the count arrives. On fetch failure the loader settles
    // with a null count and loading=false, so we fall through and fail open to the form.
    if (subscriptionCount === null && subscriptionCountLoading) {
        return (
            <div className="py-8 flex-1 min-h-0 flex items-center justify-center">
                <Spinner className="text-2xl" />
            </div>
        )
    }

    if (isFreeTierCreateAtLimit(subscriptionCount)) {
        return (
            <div className="flex flex-1 flex-col min-h-0">
                <LemonModal.Header>
                    <div className="flex items-center gap-2">
                        <LemonButton icon={<IconChevronLeft />} onClick={onCancel} size="xsmall" />
                        <h3>New Subscription</h3>
                    </div>
                </LemonModal.Header>
                <UsageLimitPaywall
                    title="Subscription limit reached"
                    description={
                        <>
                            <Link to={urls.subscriptions()}>Delete an existing subscription</Link> or upgrade your plan
                            to add more.
                        </>
                    }
                    limit={SubscriptionFreeTierLimit.COUNT}
                    currentUsage={subscriptionCount ?? undefined}
                    unit="subscriptions allowed on your plan"
                    background={false}
                    className="py-8 flex-1 min-h-0 justify-center"
                />
            </div>
        )
    }
    return <>{children}</>
}

export function SubscriptionFormSkeleton(): JSX.Element {
    return (
        <div className="flex min-h-[36rem] flex-col gap-4 p-4">
            {[
                ['w-1/3', 'w-full'],
                ['w-1/4', 'w-full'],
            ].map(([label, field], index) => (
                <div key={index} className="flex flex-col gap-2">
                    <LemonSkeleton className={`h-4 ${label}`} />
                    <LemonSkeleton className={`h-9 ${field}`} />
                </div>
            ))}
            <div className="flex flex-col gap-2">
                <LemonSkeleton className="h-4 w-1/3" />
                <div className="rounded border p-3 flex flex-wrap gap-2">
                    <LemonSkeleton className="h-9 w-16" />
                    <LemonSkeleton className="h-9 w-20" />
                    <LemonSkeleton className="h-9 w-28" />
                    <LemonSkeleton className="h-9 w-24" />
                </div>
            </div>
            <div className="flex flex-col gap-2">
                <LemonSkeleton className="h-4 w-1/4" />
                <LemonSkeleton className="h-12 w-full" />
                <LemonSkeleton className="h-12 w-full" />
            </div>
        </div>
    )
}

function DashboardInsightsField({
    dashboard,
    onDefaultsApplied,
}: {
    dashboard: DashboardType
    onDefaultsApplied: (selectedIds: number[]) => void
}): JSX.Element {
    return (
        <LemonField name="dashboard_export_insights" label="Insights to include">
            {({ value, onChange }) => (
                <InsightSelector
                    tiles={dashboard.tiles}
                    selectedInsightIds={value ?? []}
                    onChange={onChange}
                    // The logic decides whether the auto-selection resets the form to a clean state
                    // or joins a prefill's baseline — see applyDefaultSelectedInsights.
                    onDefaultsApplied={onDefaultsApplied}
                />
            )}
        </LemonField>
    )
}

export function EditSubscription({
    id,
    insightShortId,
    dashboard,
    onCancel,
    onDelete,
}: EditSubscriptionProps): JSX.Element {
    const dashboardId = dashboard?.id
    const logicProps = {
        id,
        insightShortId,
        dashboardId,
        dashboardName: dashboard?.name,
        dashboardTiles: dashboard?.tiles,
    }
    const logic = subscriptionLogic(logicProps)
    const subscriptionslogic = subscriptionsLogic({
        insightShortId,
        dashboardId,
    })

    const { members, meFirstMembers, membersLoading } = useValues(membersLogic)
    const { ensureAllMembersLoaded } = useActions(membersLogic)
    const {
        subscription,
        subscriptionLoading,
        subscriptionErrors,
        isSubscriptionSubmitting,
        subscriptionChanged,
        hasUnavailableInsights,
        lastDelivery,
        lastDeliveryLoadFailed,
        lastDeliveryLoading,
        summaryQuota,
        testDeliveryLoading,
        storedTeamsWebhookHost,
    } = useValues(logic)
    const { previewLoading, previewError, previewImageUrl, scheduleTimezone } = useValues(logic)
    const { applyDefaultSelectedInsights, generatePreview, sendTestDelivery, replaceTeamsWebhook } = useActions(logic)
    const { preflight, siteUrlMisconfigured } = useValues(preflightLogic)
    const { currentOrganization } = useValues(organizationLogic)
    const { timezone } = useValues(teamLogic)
    const { deleteSubscription } = useActions(subscriptionslogic)
    const { slackIntegrations, integrations } = useValues(integrationsLogic)
    const { dataProcessingAccepted } = useValues(maxGlobalLogic)
    const aiSubscriptionsEnabled = useFeatureFlag('SUBSCRIPTION_AI_PROMPT')
    const slackGalleryEnabled = useFeatureFlag('SUBSCRIPTION_SLACK_GALLERY')
    const slackReconnectRestriction = useIntegrationManagementRestriction()

    const emailDisabled = !preflight?.email_service_available
    const isAiPrompt = subscription?.resource_type === SubscriptionResourceTypes.AiPrompt
    // Parent-less = reached from the top-level /subscriptions page, not the kebab
    // modal on an insight/dashboard. There's nothing to snapshot here, so AI report
    // is the only valid content type — hide the snapshot/AI toggle entirely.
    const isParentless = !insightShortId && !dashboardId
    const availableFrequencyOptions = subscription?.interval === 1 ? frequencyOptionsSingular : frequencyOptionsPlural

    const aiGate = getAiSubscriptionGate({
        isAiPrompt,
        isParentless,
        isEditing: true,
        aiConsentApproved: Boolean(currentOrganization?.is_ai_data_processing_approved),
        isCloud: Boolean(preflight?.cloud),
        isDebug: Boolean(preflight?.is_debug),
        aiFlagEnabled: Boolean(aiSubscriptionsEnabled),
    })
    const subscriptionLoaded = !!subscription?.target_type

    if (subscriptionLoading) {
        return <SubscriptionFormSkeleton />
    }

    if (!subscriptionLoaded) {
        return (
            <div className="p-4 text-center">
                <h2>Not found</h2>
                <p>This subscription could not be found. It may have been deleted.</p>
            </div>
        )
    }

    const _onDelete = (): void => {
        deleteSubscription(id)
        onDelete()
    }

    const nextDeliveryDate = subscription ? getNextDeliveryDate(subscription, scheduleTimezone) : null

    let saveDisabledReason: string | undefined = undefined
    if (aiGate.submitBlocked) {
        saveDisabledReason = AI_NOT_ALLOWED_REASON
    } else if (!subscriptionChanged && !hasUnavailableInsights) {
        saveDisabledReason = 'No changes to save'
    }

    return (
        <Form
            logic={subscriptionLogic}
            props={logicProps}
            formKey="subscription"
            enableFormOnSubmit
            className="flex flex-1 flex-col min-h-0"
        >
            <LemonModal.Header>
                <div className="flex items-center gap-2">
                    <LemonButton icon={<IconChevronLeft />} onClick={onCancel} size="xsmall" />

                    <h3>Edit subscription</h3>
                </div>
            </LemonModal.Header>

            <LemonModal.Content className="deprecated-space-y-2 flex-1 min-h-0">
                {!subscription ? (
                    subscriptionLoading ? (
                        <div className="deprecated-space-y-4">
                            <LemonSkeleton className="w-1/2 h-4" />
                            <LemonSkeleton.Row />
                            <LemonSkeleton className="w-1/2 h-4" />
                            <LemonSkeleton.Row />
                            <LemonSkeleton className="w-1/2 h-4" />
                            <LemonSkeleton.Row />
                        </div>
                    ) : (
                        <div className="p-4 text-center">
                            <h2>Not found</h2>
                            <p>This subscription could not be found. It may have been deleted.</p>
                        </div>
                    )
                ) : (
                    <>
                        {subscription?.created_by ? (
                            <UserActivityIndicator
                                at={subscription.created_at}
                                by={subscription.created_by}
                                prefix="Created"
                                className="mb-4"
                            />
                        ) : null}

                        {siteUrlMisconfigured && (
                            <LemonBanner type="warning">
                                <>
                                    Your <code>SITE_URL</code> environment variable seems misconfigured. Your{' '}
                                    <code>SITE_URL</code> is set to{' '}
                                    <b>
                                        <code>{preflight?.site_url}</code>
                                    </b>{' '}
                                    but you're currently browsing this page from{' '}
                                    <b>
                                        <code>{window.location.origin}</code>
                                    </b>
                                    . <br />
                                    If this value is not configured correctly PostHog may be unable to correctly send
                                    Subscriptions.{' '}
                                    <Link
                                        to="https://posthog.com/docs/configuring-posthog/environment-variables?utm_medium=in-product&utm_campaign=subcriptions-system-status-site-url-misconfig"
                                        target="_blank"
                                        targetBlankIcon
                                    >
                                        Learn more
                                    </Link>
                                </>
                            </LemonBanner>
                        )}

                        <div className="flex gap-4 items-end">
                            <LemonField className="flex-auto" name="title" label="Name">
                                <LemonInput placeholder="e.g. Weekly team report" />
                            </LemonField>
                            <LemonField name="enabled" className="pb-2">
                                {({ value, onChange }) => (
                                    <LemonSwitch
                                        checked={value !== false}
                                        onChange={onChange}
                                        data-attr="subscription-enabled"
                                        label="Enabled"
                                    />
                                )}
                            </LemonField>
                        </div>

                        {aiGate.showResourceTypeToggle && (
                            <LemonField name="resource_type" label="What to send">
                                {({ value, onChange }) => (
                                    <LemonSegmentedButton
                                        value={value}
                                        onChange={onChange}
                                        fullWidth
                                        options={[
                                            {
                                                value: SubscriptionResourceTypes.Insight,
                                                label: 'Insight or dashboard snapshot',
                                            },
                                            {
                                                value: SubscriptionResourceTypes.AiPrompt,
                                                label: 'Report from a prompt (beta)',
                                                disabledReason: !aiGate.aiOptionEnabled
                                                    ? AI_NOT_ALLOWED_REASON
                                                    : undefined,
                                            },
                                        ]}
                                    />
                                )}
                            </LemonField>
                        )}

                        {dashboard?.tiles && !isAiPrompt && (
                            <DashboardInsightsField
                                dashboard={dashboard}
                                onDefaultsApplied={applyDefaultSelectedInsights}
                            />
                        )}

                        {aiGate.showConsentHint && (
                            <LemonBanner type="info" className="text-sm">
                                <AiConsentGateMessage />
                            </LemonBanner>
                        )}

                        {isAiPrompt ? (
                            <>
                                <AiPromptSubscriptionIntroduction />
                                <AiPromptFields
                                    prompt={subscription.prompt}
                                    targetType={subscription.target_type}
                                    windowMode={subscription.ai_prompt_config?.window?.mode}
                                    consentBanner={
                                        aiGate.showAiFormConsentBanner ? <AiConsentGateMessage /> : undefined
                                    }
                                    onSelectAnalysisWindow={logic.actions.selectAiAnalysisWindow}
                                    onSelectExample={logic.actions.selectAiExamplePrompt}
                                />
                            </>
                        ) : null}

                        <LemonField name="target_type" label="Destination">
                            <LemonSelect options={targetTypeOptions} />
                        </LemonField>

                        {subscription.target_type === 'email' ? (
                            <>
                                {emailDisabled && (
                                    <LemonBanner type="error">
                                        <>
                                            Email subscriptions are not currently possible as this PostHog instance
                                            isn't{' '}
                                            <Link
                                                to="https://posthog.com/docs/self-host/configure/email"
                                                target="_blank"
                                                targetBlankIcon
                                            >
                                                configured&nbsp;to&nbsp;send&nbsp;emails&nbsp;
                                            </Link>
                                            .
                                        </>
                                    </LemonBanner>
                                )}

                                <LemonField
                                    name="target_value"
                                    label="Who do you want to subscribe"
                                    help="Enter the email addresses of the users you want to share with"
                                >
                                    {({ value, onChange }) => (
                                        <LemonInputSelect
                                            onChange={(val) => onChange(val.join(','))}
                                            value={value?.split(',').filter(Boolean)}
                                            disabled={emailDisabled}
                                            mode="multiple"
                                            allowCustomValues
                                            data-attr="subscribed-emails"
                                            options={usersLemonSelectOptions(meFirstMembers.map((x) => x.user))}
                                            loading={membersLoading}
                                            onFocus={() => {
                                                if (!members) {
                                                    ensureAllMembersLoaded()
                                                }
                                            }}
                                            placeholder="Enter an email address"
                                        />
                                    )}
                                </LemonField>

                                <LemonField name="invite_message" label="Message" showOptional>
                                    <LemonTextArea placeholder="Your message to new subscribers (optional)" />
                                </LemonField>
                            </>
                        ) : null}

                        {subscription.target_type === 'slack' ? (
                            <>
                                {!slackIntegrations?.length ? (
                                    <SlackNotConfiguredBanner />
                                ) : (
                                    <>
                                        <LemonField name="integration_id" label="Slack connection">
                                            {({ value, onChange }) => (
                                                <IntegrationChoice
                                                    integration="slack"
                                                    value={value}
                                                    onChange={(newValue) => {
                                                        // value === null is the initial auto-select
                                                        // rather than a user switch.
                                                        if (value === null && typeof newValue === 'number') {
                                                            logic.actions.applyDefaultIntegration(newValue)
                                                            return
                                                        }
                                                        onChange(newValue)
                                                        if (value !== null && newValue !== value) {
                                                            logic.actions.setSubscriptionValue('target_value', '')
                                                        }
                                                    }}
                                                />
                                            )}
                                        </LemonField>

                                        {subscription.integration_id && (
                                            <LemonField
                                                name="target_value"
                                                label="Which Slack channel to send reports to"
                                                help={
                                                    <>
                                                        Private channels are only shown if you have{' '}
                                                        <Link
                                                            to="https://posthog.com/docs/webhooks/slack"
                                                            target="_blank"
                                                        >
                                                            added the PostHog Slack App
                                                        </Link>{' '}
                                                        to them. You can also paste the channel ID (e.g.{' '}
                                                        <code>C1234567890</code>) to search for channels.
                                                    </>
                                                }
                                            >
                                                {({ value, onChange }) => {
                                                    const selectedIntegration = integrations?.find(
                                                        (i) => i.id === subscription.integration_id
                                                    )
                                                    return selectedIntegration ? (
                                                        <SlackChannelPicker
                                                            value={value}
                                                            onChange={onChange}
                                                            integration={selectedIntegration}
                                                        />
                                                    ) : (
                                                        <></>
                                                    )
                                                }}
                                            </LemonField>
                                        )}

                                        {!isAiPrompt &&
                                            (slackGalleryEnabled ||
                                                subscription.delivery_config?.post_all_insights_in_main_message) &&
                                            subscription.integration_id &&
                                            subscription.target_value &&
                                            (() => {
                                                const selectedIntegration = integrations?.find(
                                                    (integration) => integration.id === subscription.integration_id
                                                )
                                                if (!selectedIntegration?.files_write_requestable) {
                                                    return null
                                                }
                                                const hasFilesWrite = integrationHasFilesWrite(selectedIntegration)
                                                return (
                                                    <LemonField
                                                        name={['delivery_config', 'post_all_insights_in_main_message']}
                                                        help="Posts all insight images together in the main Slack message instead of one per threaded reply."
                                                    >
                                                        {({ value, onChange }) => (
                                                            <div className="border rounded">
                                                                <LemonSwitch
                                                                    className="py-2"
                                                                    checked={Boolean(value && hasFilesWrite)}
                                                                    onChange={onChange}
                                                                    disabledReason={
                                                                        hasFilesWrite
                                                                            ? undefined
                                                                            : 'Reconnect Slack below to grant the file-upload permission.'
                                                                    }
                                                                    fullWidth
                                                                    label="Post all insights in the main message"
                                                                />
                                                                {!hasFilesWrite && (
                                                                    <div className="flex items-center gap-2 border-t px-2 py-2">
                                                                        <IconInfo className="text-base text-secondary shrink-0" />
                                                                        <span className="flex-1 text-xs text-secondary">
                                                                            Posting all insights together needs the
                                                                            Slack file-upload permission (
                                                                            <code>files:write</code>). Reconnect Slack
                                                                            to grant it, then return here.
                                                                        </span>
                                                                        <LemonButton
                                                                            type="secondary"
                                                                            size="xsmall"
                                                                            to={api.integrations.authorizeUrl({
                                                                                kind: selectedIntegration.kind,
                                                                                next: window.location.pathname,
                                                                            })}
                                                                            disableClientSideRouting
                                                                            disabledReason={slackReconnectRestriction}
                                                                            data-attr="subscription-slack-reconnect"
                                                                        >
                                                                            Reconnect Slack
                                                                        </LemonButton>
                                                                    </div>
                                                                )}
                                                            </div>
                                                        )}
                                                    </LemonField>
                                                )
                                            })()}
                                    </>
                                )}
                            </>
                        ) : null}

                        {subscription.target_type === 'teams' ? (
                            <LemonField
                                name="target_value"
                                label="Microsoft Teams webhook URL"
                                help={
                                    <>
                                        In Teams, add the Workflows app to the channel you want reports in, then pick
                                        the template for posting to a channel when a webhook request is received. Paste
                                        the URL it gives you here. Anyone with that URL can post to the channel, so keep
                                        it private.
                                    </>
                                }
                            >
                                {storedTeamsWebhookHost ? (
                                    <div className="flex gap-2 items-center p-1 rounded border border-dashed">
                                        <span className="flex-1 p-1 text-secondary">
                                            Posting to {storedTeamsWebhookHost}. The saved URL is not shown here.
                                        </span>
                                        <LemonButton
                                            onClick={replaceTeamsWebhook}
                                            size="small"
                                            type="secondary"
                                            data-attr="subscription-teams-webhook-replace"
                                        >
                                            Replace
                                        </LemonButton>
                                    </div>
                                ) : (
                                    <LemonInput
                                        placeholder="https://prod-00.westeurope.logic.azure.com/workflows/..."
                                        autoComplete="off"
                                        data-attr="subscription-teams-webhook-url"
                                    />
                                )}
                            </LemonField>
                        ) : null}

                        <div>
                            <LemonLabel className="mb-2">Recurrence</LemonLabel>
                            <div className="rounded border p-2">
                                <div className="flex gap-2 items-center flex-wrap">
                                    <span>Send every</span>
                                    <LemonField name="interval">
                                        <LemonSelect options={intervalOptions} />
                                    </LemonField>
                                    {/* The error renders under the box instead, because an error node
                                        inside this inline row breaks the "Send every ... at ..." layout. */}
                                    <LemonField name="frequency" renderError={() => null}>
                                        <LemonSelect options={availableFrequencyOptions} />
                                    </LemonField>

                                    {shouldShowDayPicker(subscription.frequency, subscription.interval) && (
                                        <>
                                            <LemonField name="byweekday">
                                                {({ value, onChange }) => (
                                                    <SubscriptionDayPicker value={value ?? []} onChange={onChange} />
                                                )}
                                            </LemonField>
                                        </>
                                    )}
                                    {subscription.frequency === 'monthly' && (
                                        <>
                                            <span>on the</span>
                                            <LemonField name="bysetpos">
                                                {({ value, onChange }) => (
                                                    <LemonSelect
                                                        options={bysetposOptions}
                                                        value={value ? String(value) : null}
                                                        onChange={(val) => {
                                                            onChange(val === null ? null : Number(val))
                                                        }}
                                                    />
                                                )}
                                            </LemonField>
                                            <LemonField name="byweekday">
                                                {({ value, onChange }) => {
                                                    const isWeekday =
                                                        value?.length === 5 &&
                                                        value.every((d: string) => WEEKDAYS.has(d))
                                                    let displayValue = null
                                                    if (isWeekday) {
                                                        displayValue = 'weekday'
                                                    } else if (value?.length === 1) {
                                                        displayValue = value[0]
                                                    } else if (value) {
                                                        displayValue = 'day'
                                                    }

                                                    return (
                                                        <LemonSelect
                                                            dropdownMatchSelectWidth={false}
                                                            options={monthlyWeekdayOptions}
                                                            value={displayValue}
                                                            onChange={(val) => {
                                                                if (val === 'day') {
                                                                    onChange(weekdayOptions.map(({ value }) => value))
                                                                    return
                                                                }
                                                                if (val === 'weekday') {
                                                                    onChange([...WEEKDAYS])
                                                                    return
                                                                }
                                                                onChange([val])
                                                            }}
                                                        />
                                                    )
                                                }}
                                            </LemonField>
                                        </>
                                    )}
                                    <span>at</span>
                                    <LemonField name="start_date">
                                        {({ value, onChange }) => (
                                            <SubscriptionTimePicker
                                                value={value}
                                                timezone={timezone}
                                                onChange={onChange}
                                            />
                                        )}
                                    </LemonField>
                                </div>
                            </div>
                            {typeof subscriptionErrors.frequency === 'string' && (
                                <div className="mt-1">
                                    <LemonField.Error error={subscriptionErrors.frequency} />
                                </div>
                            )}
                            {nextDeliveryDate && (
                                <div className="text-sm text-secondary mt-1">
                                    Next delivery:{' '}
                                    <TZLabel
                                        time={dayjs(nextDeliveryDate)}
                                        displayTimezone={timezone}
                                        formatDate="ddd, MMM D"
                                        formatTime="h:mm A"
                                        timestampStyle="absolute"
                                    />{' '}
                                    <ProjectTimezoneHint />
                                </div>
                            )}
                            <div className="flex items-center justify-between gap-2 mt-1">
                                <div className="text-sm text-secondary">
                                    <LastDeliveryStatus
                                        lastDelivery={lastDelivery}
                                        loading={lastDeliveryLoading}
                                        failed={lastDeliveryLoadFailed}
                                        timezone={timezone}
                                    />
                                    {' · '}
                                    <Link to={urls.subscription(id)}>View history</Link>
                                </div>
                                <LemonButton
                                    type="secondary"
                                    size="small"
                                    icon={<IconSend />}
                                    onClick={sendTestDelivery}
                                    loading={testDeliveryLoading}
                                    disabledReason={
                                        subscription.enabled === false
                                            ? 'Re-enable this subscription before sending a test delivery'
                                            : undefined
                                    }
                                >
                                    Send test delivery
                                </LemonButton>
                            </div>
                        </div>

                        {/*
                         * Delivery options: the AI-summary toggle is hidden for AI-prompt subs, which are
                         * themselves an LLM report — a summary of a summary. The test-run toggle always
                         * renders; it is disabled (with a reason) while the subscription is disabled.
                         */}
                        <div className="flex flex-col gap-2">
                            <LemonLabel className="mb-2">Settings</LemonLabel>
                            {!isAiPrompt && (
                                <>
                                    <LemonField name={['delivery_config', 'image_size']}>
                                        {({ value, onChange }) => (
                                            <ImageSize
                                                value={value}
                                                onChange={onChange}
                                                description="Applies to each insight image in this subscription. Leave a dimension blank for automatic sizing. Content fits without stretching or cropping."
                                            />
                                        )}
                                    </LemonField>
                                    <LemonField name="summary_enabled">
                                        {({ value, onChange }) => (
                                            <AIConsentPopoverWrapper>
                                                <LemonSwitch
                                                    checked={value}
                                                    onChange={onChange}
                                                    bordered
                                                    label="Include an automatic AI summary"
                                                    fullWidth
                                                    disabledReason={
                                                        !dataProcessingAccepted && !value
                                                            ? 'Your organization needs to approve AI data processing before enabling AI summaries'
                                                            : summaryQuota?.at_limit && !value
                                                              ? `Plan limit reached (${summaryQuota.limit} active AI summaries). See details below.`
                                                              : undefined
                                                    }
                                                />
                                            </AIConsentPopoverWrapper>
                                        )}
                                    </LemonField>

                                    {summaryQuota?.at_limit &&
                                        !subscription.summary_enabled &&
                                        summaryQuota.limit !== null && (
                                            <UsageLimitPaywall
                                                title="AI summary limit reached"
                                                description="Disable an existing AI summary or upgrade your plan to add more."
                                                limit={summaryQuota.limit}
                                                currentUsage={summaryQuota.active_count}
                                                unit="active AI summaries on your plan"
                                            />
                                        )}

                                    {subscription.summary_enabled && (
                                        <LemonField
                                            name="summary_prompt_guide"
                                            label="Context for the AI summary"
                                            showOptional
                                        >
                                            <LemonTextArea
                                                placeholder="e.g. This is a daily revenue health check - focus on revenue drop-off and churn signals"
                                                maxLength={500}
                                            />
                                        </LemonField>
                                    )}
                                </>
                            )}

                            <div>
                                <LemonField name="send_test_now">
                                    {({ value, onChange }) => (
                                        <LemonSwitch
                                            checked={subscription?.enabled === false ? false : value}
                                            onChange={onChange}
                                            bordered
                                            fullWidth
                                            label="Send a test run now"
                                            disabledReason={
                                                subscription?.enabled === false
                                                    ? 'This subscription is disabled — re-enable it to send a test run'
                                                    : undefined
                                            }
                                        />
                                    )}
                                </LemonField>
                                <p className="text-xs text-secondary mt-1 mb-0">
                                    On save we send this report once to the destination above, so you can confirm it
                                    looks right. Turn this off to wait for the next scheduled delivery
                                    {nextDeliveryDate && (
                                        <>
                                            {' ('}
                                            <TZLabel
                                                time={dayjs(nextDeliveryDate)}
                                                displayTimezone={timezone}
                                                formatDate="ddd, MMM D"
                                                formatTime="h:mm A"
                                                timestampStyle="absolute"
                                            />
                                            )
                                        </>
                                    )}
                                    .
                                </p>
                            </div>
                        </div>

                        {insightShortId && !isAiPrompt && (
                            <div>
                                <LemonLabel className="mb-2">Preview</LemonLabel>
                                <div className="border rounded p-2">
                                    <LemonButton
                                        type="secondary"
                                        onClick={generatePreview}
                                        loading={previewLoading}
                                        disabled={previewLoading}
                                        size="small"
                                    >
                                        Generate preview
                                    </LemonButton>

                                    {previewError && (
                                        <LemonBanner type="error" className="mt-2">
                                            {previewError}
                                        </LemonBanner>
                                    )}

                                    {previewImageUrl && (
                                        <div className="mt-2 border rounded">
                                            <img
                                                src={previewImageUrl}
                                                alt="Subscription export preview"
                                                className="w-full"
                                            />
                                        </div>
                                    )}
                                </div>
                            </div>
                        )}
                    </>
                )}
            </LemonModal.Content>

            <LemonModal.Footer>
                <div className="flex-1">
                    {subscription && (
                        <LemonButton
                            type="secondary"
                            status="danger"
                            onClick={_onDelete}
                            disabled={subscriptionLoading}
                        >
                            Delete subscription
                        </LemonButton>
                    )}
                </div>
                <LemonButton type="secondary" onClick={onCancel}>
                    Cancel
                </LemonButton>
                <LemonButton
                    type="primary"
                    htmlType="submit"
                    loading={isSubscriptionSubmitting}
                    disabledReason={saveDisabledReason}
                >
                    Save
                </LemonButton>
            </LemonModal.Footer>
        </Form>
    )
}
