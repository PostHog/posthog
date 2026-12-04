// PROTOTYPE (throwaway): Variant B's canvas with no data, a preview of the path picked in the rail.
import { IconArrowRight } from '@posthog/icons'
import { LemonButton, LemonTag } from '@posthog/lemon-ui'

import { LINKS } from '../prototypeData'
import { SendFromCodePanel } from '../shared/SendFromCodePanel'
import type { StarterPath } from './ReadinessRail'

function FlowNode({ kind, title, detail }: { kind: string; title: string; detail: string }): JSX.Element {
    return (
        <div className="w-full max-w-sm rounded border bg-surface-primary px-3 py-2">
            <div className="text-[10px] font-semibold uppercase tracking-wide text-secondary">{kind}</div>
            <div className="text-sm font-semibold">{title}</div>
            <div className="text-xs text-secondary">{detail}</div>
        </div>
    )
}

function Connector(): JSX.Element {
    return <div className="h-5 w-px bg-border-bold" />
}

function WorkflowPreview(): JSX.Element {
    return (
        <>
            <div className="flex flex-col items-center rounded bg-surface-secondary px-4 py-6">
                <FlowNode kind="Trigger" title="User signed up" detail="Event: user signed up" />
                <Connector />
                <FlowNode kind="Delay" title="Wait 1 day" detail="Gives people time to look around first" />
                <Connector />
                <FlowNode
                    kind="Email"
                    title="Welcome to Acme App"
                    detail="From the sandbox sender until your domain is ready"
                />
                <Connector />
                <FlowNode kind="Exit" title="Done" detail="People leave the workflow after the email" />
            </div>
            <div className="flex flex-wrap gap-2">
                <LemonButton type="primary" to={LINKS.workflowNew} sideIcon={<IconArrowRight />}>
                    Start from this workflow
                </LemonButton>
                <LemonButton type="secondary" to={LINKS.workflowNew}>
                    Start blank
                </LemonButton>
            </div>
        </>
    )
}

function BroadcastPreview(): JSX.Element {
    return (
        <>
            <div className="grid gap-3 rounded bg-surface-secondary p-4 @min-[48rem]/main-content:grid-cols-2">
                <div className="flex flex-col gap-2">
                    <div className="text-xs font-semibold uppercase text-secondary">Audience</div>
                    <div className="rounded border bg-surface-primary px-3 py-2 text-sm">
                        Cohort <strong>Beta testers</strong> · 312 people
                    </div>
                    <div className="text-xs font-semibold uppercase text-secondary">When</div>
                    <div className="rounded border bg-surface-primary px-3 py-2 text-sm">
                        Monday 09:00 in each person's time zone
                    </div>
                </div>
                <div className="rounded border bg-surface-primary">
                    <div className="border-b px-3 py-2 text-sm font-semibold">You're invited to the Acme App beta</div>
                    <div className="px-3 py-3 text-xs text-secondary">
                        Hi there, we're opening shared workspaces to a small group first. Want in?
                    </div>
                </div>
            </div>
            <div>
                <LemonButton type="primary" to={LINKS.broadcastNew} sideIcon={<IconArrowRight />}>
                    Create this broadcast
                </LemonButton>
            </div>
        </>
    )
}

function CodePreview(): JSX.Element {
    return (
        <>
            <div className="rounded bg-surface-secondary p-4">
                <SendFromCodePanel />
            </div>
            <div className="flex flex-wrap gap-2">
                <LemonButton type="primary" to={LINKS.transactionalNew} sideIcon={<IconArrowRight />}>
                    Create a transactional email
                </LemonButton>
                <LemonButton type="secondary" to={LINKS.transactional}>
                    See the API reference
                </LemonButton>
            </div>
        </>
    )
}

const COPY: Record<StarterPath, { title: string; lead: string }> = {
    workflow: {
        title: 'Your first workflow',
        lead: 'A workflow sends an email when something happens in your product. This one welcomes new signups.',
    },
    broadcast: {
        title: 'Your first broadcast',
        lead: 'A broadcast sends one email to a group of people, now or at a set time.',
    },
    code: {
        title: 'Send from your code or agent',
        lead: 'Your backend sends a transactional email with one API call, or your coding agent sets it up through the PostHog MCP.',
    },
}

export function SetupPreviewCanvas({ path }: { path: StarterPath }): JSX.Element {
    return (
        <div className="flex min-w-0 flex-col gap-4 rounded border bg-surface-primary p-4">
            <div>
                <div className="flex items-center gap-2">
                    <h3 className="m-0 text-base font-semibold">{COPY[path].title}</h3>
                    <LemonTag type="muted" size="small">
                        Preview
                    </LemonTag>
                </div>
                <p className="m-0 text-sm text-secondary">{COPY[path].lead}</p>
            </div>
            {path === 'workflow' && <WorkflowPreview />}
            {path === 'broadcast' && <BroadcastPreview />}
            {path === 'code' && <CodePreview />}
        </div>
    )
}
