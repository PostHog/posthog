import type { Meta, StoryObj } from '@storybook/react'
import * as React from 'react'

import { Button } from './button'
import {
    Callout,
    CalloutActions,
    CalloutClose,
    CalloutContent,
    CalloutDescription,
    CalloutIcon,
    CalloutTitle,
    type CalloutTone,
} from './callout'
import { CalloutStack } from './callout-stack'

type Notice = {
    id: string
    tone: CalloutTone
    title?: string
    description: string
    action?: string
}

const NOTICES: Notice[] = [
    {
        id: 'retention',
        tone: 'warning',
        description: "This insight's date range goes beyond your 1-year data retention.",
        action: 'Upgrade plan',
    },
    {
        id: 'billing',
        tone: 'destructive',
        title: 'Your last payment failed',
        description: 'Update your card to keep ingesting events after the 12th.',
        action: 'Update card',
    },
    {
        id: 'funnels',
        tone: 'info',
        description: 'Funnels now count conversions inside the window you pick. Older funnels keep their setting.',
    },
    {
        id: 'sync',
        tone: 'success',
        description: 'Your Stripe source finished its first sync.',
    },
    {
        id: 'beta',
        tone: 'default',
        description: 'You are on the beta of the new dashboards. Send feedback from the help menu.',
    },
]

function NoticeCallout({ notice, onDismiss }: { notice: Notice; onDismiss?: () => void }): React.ReactElement {
    return (
        <Callout tone={notice.tone}>
            <CalloutIcon />
            <CalloutContent>
                {notice.title && <CalloutTitle>{notice.title}</CalloutTitle>}
                <CalloutDescription>{notice.description}</CalloutDescription>
            </CalloutContent>
            {notice.action && (
                <CalloutActions>
                    <Button variant="outline">{notice.action}</Button>
                </CalloutActions>
            )}
            {onDismiss && <CalloutClose onClick={onDismiss} />}
        </Callout>
    )
}

function DismissibleStack({
    animateIn,
    ...stackProps
}: Omit<React.ComponentProps<typeof CalloutStack>, 'children'>): React.ReactElement {
    const [notices, setNotices] = React.useState(NOTICES)
    const [key, setKey] = React.useState(0)
    const reset = (): void => {
        setNotices(NOTICES)
        // Remount, so `animateIn` plays again.
        setKey((k) => k + 1)
    }
    return (
        <div className="flex max-w-xl flex-col items-start gap-4">
            <Button variant="outline" onClick={reset}>
                Reset
            </Button>
            <div className="w-full">
                <CalloutStack key={key} animateIn={animateIn} {...stackProps}>
                    {notices.map((notice) => (
                        <NoticeCallout
                            key={notice.id}
                            notice={notice}
                            onDismiss={() => setNotices((current) => current.filter((n) => n.id !== notice.id))}
                        />
                    ))}
                </CalloutStack>
            </div>
        </div>
    )
}

const meta: Meta<typeof CalloutStack> = {
    title: 'Primitives/Callout stack',
    component: CalloutStack,
    tags: ['autodocs'],
    parameters: { controls: { disable: true } },
}

export default meta
type Story = StoryObj<typeof meta>

export const Default: Story = {
    render: () => <DismissibleStack />,
}

/** The callouts fall into place one after another when the stack mounts. Press Reset to replay it. */
export const AnimateIn: Story = {
    render: () => <DismissibleStack animateIn />,
}

/** One tone icon per callout replaces the previous and next buttons. Click an icon to bring its callout to the front. */
export const IconIndicator: Story = {
    render: () => <DismissibleStack indicator="icons" />,
}

/**
 * One callout counts the others and shows their tones. Show all opens every callout in a panel over the content
 * below, so the page does not move. Escape or a click outside closes it.
 */
export const Summary: Story = {
    render: () => (
        <div className="flex max-w-xl flex-col gap-4">
            <DismissibleStack variant="summary" />
            <PlaceholderPage />
        </div>
    ),
}

/**
 * A stack with no navigation. A click anywhere on it, other than a button or link, unfolds every callout over the
 * content below. Escape or a click outside folds it back.
 */
export const Expand: Story = {
    render: () => (
        <div className="flex max-w-xl flex-col gap-4">
            <DismissibleStack variant="expand" />
            <PlaceholderPage />
        </div>
    ),
}

function PlaceholderPage(): React.ReactElement {
    return (
        <div className="flex flex-col gap-4">
            <div className="flex flex-col gap-1">
                <div className="text-base font-semibold">Weekly active users</div>
                <div className="text-xs text-muted-foreground">Last 90 days, grouped by week</div>
            </div>
            <div className="flex h-40 items-end gap-2 rounded-lg border border-border p-4">
                {[40, 55, 48, 62, 70, 66, 74, 81, 78, 86, 90, 95].map((height, i) => (
                    <div key={i} className="flex-1 rounded-sm bg-primary/60" style={{ height: `${height}%` }} />
                ))}
            </div>
            <div className="flex flex-col gap-2">
                {['Signed up', 'Created a dashboard', 'Invited a teammate'].map((step) => (
                    <div key={step} className="flex justify-between rounded-md border border-border px-3 py-2 text-xs">
                        <span>{step}</span>
                        <span className="text-muted-foreground">{Math.round(step.length * 3.1)}%</span>
                    </div>
                ))}
            </div>
        </div>
    )
}

export const TwoCallouts: Story = {
    render: () => (
        <div className="max-w-xl">
            <CalloutStack>
                {NOTICES.slice(2, 4).map((notice) => (
                    <NoticeCallout key={notice.id} notice={notice} onDismiss={() => {}} />
                ))}
            </CalloutStack>
        </div>
    ),
}

/** With one callout, the stack renders it as a plain Callout: no navigation and no peeking edges. */
export const SingleCallout: Story = {
    render: () => (
        <div className="max-w-xl">
            <CalloutStack>
                <NoticeCallout notice={NOTICES[0]} onDismiss={() => {}} />
            </CalloutStack>
        </div>
    ),
}

/** Without a close button, the navigation takes the top-right corner. */
export const NotDismissible: Story = {
    render: () => (
        <div className="max-w-xl">
            <CalloutStack>
                {NOTICES.map((notice) => (
                    <NoticeCallout key={notice.id} notice={notice} />
                ))}
            </CalloutStack>
        </div>
    ),
}

/** When the text gets narrower than 16rem, the actions wrap under it, as in a lone Callout. */
export const Narrow: Story = {
    render: () => (
        <div className="w-96">
            <CalloutStack>
                {NOTICES.map((notice) => (
                    <NoticeCallout key={notice.id} notice={notice} onDismiss={() => {}} />
                ))}
            </CalloutStack>
        </div>
    ),
}

export const Controlled: Story = {
    render: function ControlledStory() {
        const [index, setIndex] = React.useState(1)
        return (
            <div className="flex max-w-xl flex-col items-start gap-4">
                <div className="flex gap-2">
                    {NOTICES.map((notice, i) => (
                        <Button
                            key={notice.id}
                            variant={i === index ? 'primary' : 'outline'}
                            onClick={() => setIndex(i)}
                        >
                            {i + 1}
                        </Button>
                    ))}
                </div>
                <div className="w-full">
                    <CalloutStack index={index} onIndexChange={setIndex}>
                        {NOTICES.map((notice) => (
                            <NoticeCallout key={notice.id} notice={notice} onDismiss={() => {}} />
                        ))}
                    </CalloutStack>
                </div>
            </div>
        )
    },
}
