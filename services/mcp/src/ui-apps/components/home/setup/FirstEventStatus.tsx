import { Check, RefreshCw } from 'lucide-react'

import { Button, Spinner, Text } from '@posthog/quill'

import type { CheckStopReason } from '../../../apps/get-started-card'

export type FirstEventCheck =
    | { state: 'checking' }
    | { state: 'received' }
    | { state: 'stopped'; reason: CheckStopReason }

export function FirstEventStatus({
    check,
    onCheckAgain,
}: {
    check: FirstEventCheck
    onCheckAgain: () => void
}): JSX.Element {
    if (check.state === 'received') {
        return (
            <div role="status" className="flex items-center gap-2 text-sm text-success-foreground">
                <Check className="size-4" />
                <span>PostHog received the first event.</span>
            </div>
        )
    }
    if (check.state === 'checking') {
        return (
            <div role="status" className="flex items-center gap-2 text-sm text-muted-foreground">
                <Spinner />
                <span>Waiting for the first event</span>
            </div>
        )
    }
    if (check.reason === 'unsupported' || check.reason === 'other_project') {
        return (
            <Text size="sm" variant="muted" role="status">
                Ask in the chat whether PostHog received the first event.
            </Text>
        )
    }
    return (
        <div className="flex flex-wrap items-center gap-3">
            <Text size="sm" variant="muted" role="status">
                {check.reason === 'errors'
                    ? "Couldn't check for the first event."
                    : 'Stopped waiting for the first event. Check again after you send one.'}
            </Text>
            <Button variant="outline" onClick={onCheckAgain}>
                <RefreshCw />
                Check again
            </Button>
        </div>
    )
}
