// PROTOTYPE (throwaway): Variant A with no data. A goal-first launchpad instead of empty tables.
import { IconBolt, IconCode, IconMegaphone } from '@posthog/icons'
import { LemonButton, LemonTag } from '@posthog/lemon-ui'

import { LINKS } from '../prototypeData'
import { DnsChecklist } from '../shared/DnsChecklist'
import { SendFromCodePanel } from '../shared/SendFromCodePanel'
import { TestSendForm } from '../shared/TestSendForm'

export function CommandCenterLaunchpad(): JSX.Element {
    return (
        <div className="flex flex-col gap-6">
            <section className="rounded border bg-surface-primary">
                <div className="flex flex-wrap items-center justify-between gap-2 border-b px-4 py-3">
                    <div>
                        <h3 className="m-0 text-base font-semibold">Your sender</h3>
                        <p className="m-0 text-xs text-secondary">
                            Send a test now from the sandbox, or set up your own domain for real recipients.
                        </p>
                    </div>
                    <LemonTag type="warning">Sandbox only</LemonTag>
                </div>
                <div className="grid gap-0 @min-[56rem]/main-content:grid-cols-2">
                    <div className="flex flex-col gap-2 border-b p-4 @min-[56rem]/main-content:border-b-0 @min-[56rem]/main-content:border-r">
                        <div className="text-sm font-semibold">1. Try it now</div>
                        <TestSendForm />
                    </div>
                    <div className="flex flex-col gap-2 p-4">
                        <div className="text-sm font-semibold">2. Send from your own domain</div>
                        <DnsChecklist />
                    </div>
                </div>
            </section>

            <section className="flex flex-col gap-2">
                <h3 className="m-0 text-base font-semibold">What do you want to send first?</h3>
                <div className="grid gap-3 @min-[60rem]/main-content:grid-cols-3">
                    <div className="flex flex-col gap-3 rounded border bg-surface-primary p-4">
                        <div className="flex items-center gap-2 text-sm font-semibold">
                            <IconBolt className="text-lg" />
                            Automated workflow
                        </div>
                        <p className="m-0 text-xs text-secondary">
                            Send an email when something happens in your product, such as a signup.
                        </p>
                        <div className="rounded bg-surface-secondary px-3 py-2 font-mono text-xs">
                            user signed up → wait 1 day → email “Welcome to Acme App”
                        </div>
                        <div className="mt-auto">
                            <LemonButton type="primary" size="small" to={LINKS.workflowNew}>
                                Create a workflow
                            </LemonButton>
                        </div>
                    </div>
                    <div className="flex flex-col gap-3 rounded border bg-surface-primary p-4">
                        <div className="flex items-center gap-2 text-sm font-semibold">
                            <IconMegaphone className="text-lg" />
                            One-time broadcast
                        </div>
                        <p className="m-0 text-xs text-secondary">
                            Send one email to a group of people now or at a set time, such as a launch announcement.
                        </p>
                        <div className="rounded bg-surface-secondary px-3 py-2 font-mono text-xs">
                            cohort “Beta testers” → Monday 09:00
                        </div>
                        <div className="mt-auto">
                            <LemonButton type="primary" size="small" to={LINKS.broadcastNew}>
                                Create a broadcast
                            </LemonButton>
                        </div>
                    </div>
                    <div className="flex flex-col gap-3 rounded border bg-surface-primary p-4">
                        <div className="flex items-center gap-2 text-sm font-semibold">
                            <IconCode className="text-lg" />
                            Transactional email from code
                        </div>
                        <p className="m-0 text-xs text-secondary">
                            Send password resets or receipts from your backend with one API call.
                        </p>
                        <SendFromCodePanel />
                    </div>
                </div>
            </section>
        </div>
    )
}
