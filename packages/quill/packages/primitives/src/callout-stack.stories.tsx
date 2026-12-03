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

/** Dismissing a callout removes it, and the one behind it moves to the front. */
function DismissibleStack({ animateIn }: { animateIn?: boolean }): React.ReactElement {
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
                <CalloutStack key={key} animateIn={animateIn}>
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
