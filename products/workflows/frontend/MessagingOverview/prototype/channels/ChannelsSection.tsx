// PROTOTYPE (throwaway): the Channels tab. A summary strip, then each email domain with its DNS checks and senders,
// the PostHog test sender, and grouped cards for push, Slack, SMS and webhooks. Every setup button opens the real
// setup modal or flow in place.
import { useActions, useValues } from 'kea'

import { IconAndroid, IconApple, IconBolt, IconLetter, IconPlus, IconUpload } from '@posthog/icons'
import { LemonButton, LemonSkeleton, LemonTag } from '@posthog/lemon-ui'

import { SetupTaskId } from 'lib/components/ProductSetup'
import { IntegrationsList } from 'lib/integrations/IntegrationsList'
import { integrationsLogic } from 'lib/integrations/integrationsLogic'
import { IconSlack, IconTwilio } from 'lib/lemon-ui/icons'

import { channelCatalogLogic } from '../../../Channels/channelCatalogLogic'
import { ChannelSetupModal } from '../../../Channels/ChannelSetupModal'
import { ChannelType } from '../../../Channels/MessageChannels'
import { pushTokenImportLogic } from '../../../Channels/PushTokenImport/pushTokenImportLogic'
import { PushTokenImportModal } from '../../../Channels/PushTokenImport/PushTokenImportModal'
import { SandboxEmailSenderRow } from '../../../Channels/SandboxEmailSenderRow'
import { sandboxSenderLogic } from '../../../Channels/sandboxSenderLogic'
import { setPrototypeParams } from '../prototypeParams'
import { DomainCard } from './DomainCard'
import { isDomainVerified } from './domainChecks'
import { formatVolume, useDomainVolumes } from './domainVolumes'

function SummaryTile({
    label,
    value,
    tone,
    dataAttr,
}: {
    label: string
    value: string
    tone?: 'warning' | 'success'
    dataAttr: string
}): JSX.Element {
    return (
        <div
            className="flex min-w-0 flex-col gap-0.5 rounded-lg border bg-surface-primary px-4 py-3"
            data-attr={dataAttr}
        >
            <span className="truncate text-xs text-secondary">{label}</span>
            <span
                className={
                    tone === 'warning'
                        ? 'text-xl font-semibold text-warning'
                        : tone === 'success'
                          ? 'text-xl font-semibold text-success'
                          : 'text-xl font-semibold'
                }
            >
                {value}
            </span>
        </div>
    )
}

function GroupCard({
    title,
    icon,
    description,
    kinds,
    setups,
    dataAttr,
    children,
}: {
    title: string
    icon: JSX.Element
    description: string
    kinds: ChannelType[]
    setups: { kind: ChannelType; label: string; icon: JSX.Element }[]
    dataAttr: string
    children?: React.ReactNode
}): JSX.Element {
    const { integrations } = useValues(integrationsLogic)
    const { startChannelSetup } = useActions(channelCatalogLogic)
    const { openImport } = useActions(pushTokenImportLogic)
    const connected = (integrations ?? []).filter((integration) => kinds.includes(integration.kind as ChannelType))
    return (
        <section className="flex min-w-0 flex-col gap-3 rounded-lg border bg-surface-primary p-4" data-attr={dataAttr}>
            <div className="flex flex-wrap items-center gap-2">
                <span className="text-xl text-secondary">{icon}</span>
                <h4 className="m-0 text-base font-semibold">{title}</h4>
                <LemonTag type={connected.length ? 'success' : 'muted'} size="small">
                    {connected.length ? `${connected.length} connected` : 'Not set up'}
                </LemonTag>
                <div className="ml-auto flex flex-wrap gap-1">
                    {setups.map((setup) => (
                        <LemonButton
                            key={setup.kind}
                            size="small"
                            type="secondary"
                            icon={setup.icon}
                            onClick={() => startChannelSetup(setup.kind)}
                            data-attr={`prototype-setup-${setup.kind}`}
                        >
                            {setup.label}
                        </LemonButton>
                    ))}
                </div>
            </div>
            <span className="text-xs text-secondary">{description}</span>
            {children}
            {connected.length > 0 && (
                <IntegrationsList
                    titleText=""
                    onlyKinds={kinds}
                    renderActions={(integration) =>
                        integration.kind === 'firebase' || integration.kind === 'apns' ? (
                            <LemonButton
                                type="secondary"
                                size="small"
                                icon={<IconUpload />}
                                onClick={() => openImport(integration)}
                            >
                                Import devices
                            </LemonButton>
                        ) : null
                    }
                />
            )}
        </section>
    )
}

export function ChannelsSection(): JSX.Element {
    const { setupModalOpen, setupModalType, selectedIntegration, integrations, domainGroupedEmailIntegrations } =
        useValues(integrationsLogic)
    const { closeSetupModal, markTaskAsCompleted, openSetupModal } = useActions(integrationsLogic)
    const { activeCount } = useValues(channelCatalogLogic)
    const { sandboxStatus } = useValues(sandboxSenderLogic)
    const volumes = useDomainVolumes()

    const verifiedDomains = domainGroupedEmailIntegrations.filter(isDomainVerified).length
    const needsDns = domainGroupedEmailIntegrations.length - verifiedDomains
    const pushApps = (integrations ?? []).filter((i) => i.kind === 'firebase' || i.kind === 'apns').length
    const testSenderOn = !!sandboxStatus?.integration_id

    return (
        <div className="flex flex-col gap-5" data-attr="prototype-channels">
            <ChannelSetupModal
                isOpen={setupModalOpen}
                channelType={setupModalType}
                integration={selectedIntegration || undefined}
                onClose={closeSetupModal}
                onComplete={() => {
                    markTaskAsCompleted(SetupTaskId.SetUpFirstWorkflowChannel)
                    closeSetupModal()
                }}
            />
            <PushTokenImportModal />

            <div
                className="grid grid-cols-2 gap-3 @min-[48rem]/main-content:grid-cols-3 @min-[72rem]/main-content:grid-cols-5"
                data-attr="prototype-channels-summary"
            >
                <SummaryTile
                    label="Verified domains"
                    value={String(verifiedDomains)}
                    tone={verifiedDomains ? 'success' : undefined}
                    dataAttr="prototype-summary-verified"
                />
                <SummaryTile
                    label="Need DNS attention"
                    value={String(needsDns)}
                    tone={needsDns ? 'warning' : undefined}
                    dataAttr="prototype-summary-dns"
                />
                <SummaryTile label="Push apps" value={String(pushApps)} dataAttr="prototype-summary-push" />
                <SummaryTile
                    label="PostHog test sender"
                    value={testSenderOn ? 'On' : 'Off'}
                    dataAttr="prototype-summary-test-sender"
                />
                <SummaryTile label="Active channels" value={String(activeCount)} dataAttr="prototype-summary-active" />
            </div>

            <div className="flex flex-col gap-3">
                <div className="flex items-center gap-2">
                    <h3 className="m-0 text-base font-semibold">Email domains</h3>
                    <LemonButton
                        size="small"
                        type="primary"
                        icon={<IconPlus />}
                        className="ml-auto"
                        onClick={() => openSetupModal(undefined, 'email')}
                        data-attr="prototype-add-email-domain"
                    >
                        Add email domain
                    </LemonButton>
                </div>
                {integrations === null ? (
                    <LemonSkeleton className="h-32" />
                ) : domainGroupedEmailIntegrations.length === 0 ? (
                    <div className="rounded-lg border border-dashed p-6 text-center text-sm text-secondary">
                        No email domain yet. Add one to send from your own address.
                    </div>
                ) : (
                    domainGroupedEmailIntegrations.map((group) => (
                        <DomainCard key={group.domain} group={group} volume={formatVolume(volumes, group.domain)} />
                    ))
                )}
            </div>

            <section
                className="flex flex-col gap-2 rounded-lg border bg-surface-primary p-4"
                data-attr="prototype-test-sender"
            >
                <div className="flex items-center gap-2">
                    <IconLetter className="text-xl text-secondary" />
                    <h4 className="m-0 text-base font-semibold">PostHog test sender</h4>
                    <LemonTag type={testSenderOn ? 'success' : 'muted'} size="small">
                        {testSenderOn ? 'On' : 'Off'}
                    </LemonTag>
                    <LemonTag type="highlight" size="small">
                        Sandbox
                    </LemonTag>
                </div>
                <span className="text-xs text-secondary">
                    Try email before your domain is verified. It sends from a PostHog address and only delivers to
                    verified members of your organization.
                </span>
                {testSenderOn ? (
                    <SandboxEmailSenderRow />
                ) : (
                    <span className="text-sm text-secondary">
                        The test sender turns on when you add your first email step.
                    </span>
                )}
            </section>

            <div className="grid gap-4 @min-[64rem]/main-content:grid-cols-2">
                <GroupCard
                    title="Push"
                    icon={<IconBolt />}
                    description="Send push notifications to Android with Firebase and to iOS with Apple."
                    kinds={['firebase', 'apns']}
                    setups={[
                        { kind: 'firebase', label: 'Firebase', icon: <IconAndroid /> },
                        { kind: 'apns', label: 'Apple', icon: <IconApple /> },
                    ]}
                    dataAttr="prototype-channel-push"
                />
                <GroupCard
                    title="Slack"
                    icon={<IconSlack />}
                    description="Post messages to a Slack channel from a workflow."
                    kinds={['slack']}
                    setups={[{ kind: 'slack', label: 'Connect Slack', icon: <IconPlus /> }]}
                    dataAttr="prototype-channel-slack"
                />
                <GroupCard
                    title="SMS"
                    icon={<IconTwilio />}
                    description="Send text messages through your Twilio account."
                    kinds={['twilio']}
                    setups={[{ kind: 'twilio', label: 'Connect Twilio', icon: <IconPlus /> }]}
                    dataAttr="prototype-channel-twilio"
                />
                <section
                    className="flex min-w-0 flex-col gap-3 rounded-lg border bg-surface-primary p-4"
                    data-attr="prototype-channel-webhooks"
                >
                    <div className="flex items-center gap-2">
                        <IconBolt className="text-xl text-secondary" />
                        <h4 className="m-0 text-base font-semibold">Webhooks</h4>
                        <LemonTag type="muted" size="small">
                            No setup needed
                        </LemonTag>
                    </div>
                    <span className="text-xs text-secondary">
                        Workflows call any URL with a webhook step. Transactional email can report its delivery events
                        to your own endpoint.
                    </span>
                    <LemonButton
                        size="small"
                        type="secondary"
                        className="self-start"
                        onClick={() => setPrototypeParams({ section: 'settings', sub: '' }, { push: true })}
                        data-attr="prototype-webhooks-settings"
                    >
                        Delivery webhooks in Settings
                    </LemonButton>
                </section>
            </div>
        </div>
    )
}
