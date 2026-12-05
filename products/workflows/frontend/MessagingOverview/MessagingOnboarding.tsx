import { useValues } from 'kea'

import { IconCheckCircle, IconCode, IconDecisionTree, IconMegaphone } from '@posthog/icons'
import { LemonBanner, LemonButton, LemonSkeleton, Link } from '@posthog/lemon-ui'

import { getAccessControlDisabledReason } from 'lib/utils/accessControlUtils'
import { urls } from 'scenes/urls'

import { AccessControlLevel, AccessControlResourceType } from '~/types'

import { messagingOverviewLogic } from './messagingOverviewLogic'
import { messagingSetupStatusLogic } from './messagingSetupStatusLogic'

const STARTERS = [
    {
        icon: <IconDecisionTree />,
        title: 'Workflow',
        body: 'Send an email when someone does something, such as signing up.',
        action: 'Create a workflow',
        to: urls.workflowNew(),
        dataAttr: 'messaging-overview-onboarding-workflow',
    },
    {
        icon: <IconMegaphone />,
        title: 'Broadcast',
        body: 'Send one email to a cohort, now or at a set time.',
        action: 'Create a broadcast',
        to: urls.broadcastNew(),
        dataAttr: 'messaging-overview-onboarding-broadcast',
    },
    {
        icon: <IconCode />,
        title: 'Code + MCP',
        body: 'Send receipts and password resets from your backend with one API call, or ask your coding agent to set them up through the PostHog MCP server.',
        action: 'Set up a code send',
        to: urls.transactionalNew(),
        dataAttr: 'messaging-overview-onboarding-code',
    },
]

function appPath(appUrl: string): string {
    const url = new URL(appUrl, window.location.origin)
    return `${url.pathname}${url.search}${url.hash}`
}

function SetupSteps(): JSX.Element {
    const { setupStatus, setupStatusLoading } = useValues(messagingSetupStatusLogic)

    if (!setupStatus) {
        return setupStatusLoading ? (
            <LemonSkeleton className="h-24" />
        ) : (
            <LemonBanner type="warning">
                Couldn't load your channel setup. Check it on the{' '}
                <Link to={urls.workflows('channels')}>channels page</Link>.
            </LemonBanner>
        )
    }

    return (
        <div className="flex flex-col gap-2 rounded-lg border bg-surface-primary p-4">
            <h4 className="m-0 text-sm font-semibold">
                {setupStatus.ready_to_send_email ? 'Email is ready to send' : 'Set up a channel to send from'}
            </h4>
            {setupStatus.email_sending_paused && (
                <LemonBanner type="error">
                    Email sending is paused for this project. Contact support to resume it.
                </LemonBanner>
            )}
            <ol className="m-0 flex list-none flex-col gap-1.5 p-0">
                {setupStatus.steps.map((step) => (
                    <li key={step.key} className="flex items-start gap-2 text-sm">
                        <IconCheckCircle
                            className={step.done ? 'mt-0.5 shrink-0 text-success' : 'mt-0.5 shrink-0 text-tertiary'}
                        />
                        <div className="flex min-w-0 flex-col">
                            <span className={step.done ? 'text-secondary' : 'font-medium'}>{step.title}</span>
                            {!step.done && step.key === setupStatus.next_open_step && (
                                <span className="flex flex-wrap gap-x-1 text-xs text-secondary">
                                    <span>{step.next_step}</span>
                                    <Link
                                        to={appPath(step.app_url)}
                                        data-attr="messaging-overview-onboarding-next-step"
                                    >
                                        Open
                                    </Link>
                                </span>
                            )}
                        </div>
                    </li>
                ))}
            </ol>
        </div>
    )
}

function WaitingPreview(): JSX.Element {
    return (
        <div
            className="flex flex-col gap-3 rounded-lg border border-dashed p-4"
            data-attr="messaging-overview-onboarding-waiting"
        >
            <div className="flex items-center justify-between gap-2">
                <h4 className="m-0 text-sm font-semibold">Waiting for your first send</h4>
                <span className="text-xs text-tertiary">Refresh the page after your first send</span>
            </div>
            <div className="flex h-24 items-end gap-1 opacity-40" aria-hidden>
                {['h-6', 'h-10', 'h-8', 'h-14', 'h-12', 'h-16', 'h-14', 'h-20'].map((height, index) => (
                    <div key={index} className={`flex-1 rounded-t bg-fill-highlight-100 ${height}`} />
                ))}
            </div>
            <div className="flex flex-col gap-1.5" aria-hidden>
                <LemonSkeleton className="h-4" active={false} />
                <LemonSkeleton className="h-4 w-3/4" active={false} />
            </div>
        </div>
    )
}

export function MessagingOnboarding(): JSX.Element {
    const { overview } = useValues(messagingOverviewLogic)
    const disabledReason = getAccessControlDisabledReason(AccessControlResourceType.Workflow, AccessControlLevel.Editor)
    // The overview withholds the project's sending state from a person denied any workflow, so setup stays hidden too.
    if (disabledReason || overview?.health.email_sending_paused === null) {
        return (
            <section
                className="flex flex-col gap-1 rounded-lg border border-dashed p-6 text-center"
                data-attr="messaging-overview-empty-read-only"
            >
                <h3 className="m-0 text-base font-semibold">No messages to show</h3>
                <p className="m-0 text-sm text-secondary">Messages you can view show up here with how they perform.</p>
            </section>
        )
    }
    return (
        <section className="flex flex-col gap-3" data-attr="messaging-overview-onboarding">
            <div>
                <h3 className="m-0 text-base font-semibold">Send your first message</h3>
                <p className="m-0 text-sm text-secondary">
                    Messages you send from workflows, broadcasts and your code show up here with how they perform.
                </p>
            </div>
            <div className="grid gap-3 @min-[64rem]/main-content:grid-cols-3">
                <div className="flex flex-col gap-3 @min-[64rem]/main-content:col-span-2">
                    <ul className="m-0 grid list-none gap-3 p-0 @min-[48rem]/main-content:grid-cols-3">
                        {STARTERS.map((starter) => (
                            <li
                                key={starter.dataAttr}
                                className="flex flex-col gap-2 rounded-lg border bg-surface-primary p-4"
                            >
                                <div className="flex items-center gap-2">
                                    <span className="text-lg text-secondary">{starter.icon}</span>
                                    <h4 className="m-0 text-sm font-semibold">{starter.title}</h4>
                                </div>
                                <p className="m-0 text-xs text-secondary">{starter.body}</p>
                                <LemonButton
                                    type="secondary"
                                    size="small"
                                    to={starter.to}
                                    className="mt-auto self-start"
                                    data-attr={starter.dataAttr}
                                >
                                    {starter.action}
                                </LemonButton>
                            </li>
                        ))}
                    </ul>
                    <WaitingPreview />
                </div>
                <SetupSteps />
            </div>
        </section>
    )
}
