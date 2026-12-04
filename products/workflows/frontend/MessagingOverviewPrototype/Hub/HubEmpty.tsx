// PROTOTYPE (throwaway): the overview with no messages yet. Channels and a goal first, then three ways to start.
import { IconCode, IconDecisionTree, IconMegaphone } from '@posthog/icons'
import { LemonButton } from '@posthog/lemon-ui'

import { LINKS } from '../prototypeData'
import { ChannelSetup } from '../shared/ChannelSetup'
import { usePrototypeState } from '../shared/PrototypeState'
import { SendFromCodePanel } from '../shared/SendFromCodePanel'
import { WaitingPreview } from '../shared/WaitingPreview'
import { GoalInline } from './GoalInline'

function Starter({
    icon,
    title,
    body,
    action,
    to,
    children,
    wide = false,
}: {
    wide?: boolean
    icon: JSX.Element
    title: string
    body: string
    action?: string
    to?: string
    children?: React.ReactNode
}): JSX.Element {
    return (
        <div
            className={`flex min-w-0 flex-col gap-2 rounded-lg border bg-surface-primary p-4 ${wide ? '@min-[48rem]/main-content:col-span-2' : ''}`}
        >
            <div className="flex items-center gap-2">
                <span className="text-xl text-accent">{icon}</span>
                <h4 className="m-0 text-sm font-semibold">{title}</h4>
            </div>
            <p className="m-0 text-xs text-secondary">{body}</p>
            {children}
            {action && to && (
                <LemonButton type="secondary" size="small" to={to} className="mt-auto self-start">
                    {action}
                </LemonButton>
            )}
        </div>
    )
}

export function HubEmpty(): JSX.Element {
    const { window } = usePrototypeState()
    return (
        <div className="flex flex-col gap-4" data-attr="messaging-empty">
            <div className="grid gap-4 @min-[56rem]/main-content:grid-cols-[minmax(0,1fr)_minmax(0,2fr)]">
                <div className="flex flex-col gap-4">
                    <ChannelSetup />
                    <section className="flex flex-col gap-2 rounded-lg border bg-surface-primary p-4">
                        <h3 className="m-0 text-sm font-semibold">Activation goal</h3>
                        <p className="m-0 text-sm text-secondary">
                            A message worked when someone does <GoalInline /> within {window} days of a click.
                        </p>
                        <p className="m-0 text-[11px] text-tertiary">
                            Messaging health shows bounces and limits once your first message sends.
                        </p>
                    </section>
                </div>
                <div className="flex flex-col gap-3">
                    <h3 className="m-0 text-base font-semibold">Send your first message</h3>
                    <div className="grid gap-3 @min-[48rem]/main-content:grid-cols-2">
                        <Starter
                            icon={<IconDecisionTree />}
                            title="Workflow"
                            body="Send an email or push when someone does something, like signing up. Start from the welcome series."
                            action="Start a workflow"
                            to={LINKS.workflowNew}
                        />
                        <Starter
                            icon={<IconMegaphone />}
                            title="Broadcast"
                            body="Send one email or push to a cohort, now or at a set time. Good for launches and digests."
                            action="Write a broadcast"
                            to={LINKS.broadcastNew}
                        />
                        <Starter
                            wide
                            icon={<IconCode />}
                            title="From code or MCP"
                            body="Send transactional emails and pushes from your backend, or ask your coding agent to set it up."
                        >
                            <SendFromCodePanel />
                        </Starter>
                    </div>
                </div>
            </div>
            <WaitingPreview />
        </div>
    )
}
