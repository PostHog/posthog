import { Check, RefreshCw } from 'lucide-react'

import { Button, Spinner, Text } from '@posthog/quill'

import type { FirstEventCheck } from '../apps/get-started-card'

export function FirstEventStatus({
    check,
    askToCheck,
    onCheckAgain,
}: {
    check: FirstEventCheck
    askToCheck: string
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
                {askToCheck}
            </Text>
        )
    }
    return (
        <div className="flex flex-col gap-2">
            <Text size="sm" variant="muted" role="status">
                {check.reason === 'errors'
                    ? "Couldn't check for the first event."
                    : 'Stopped waiting for the first event. Check again after you send one.'}
            </Text>
            <Button variant="outline" size="sm" className="self-start" onClick={onCheckAgain}>
                <RefreshCw className="size-3.5" />
                Check again
            </Button>
        </div>
    )
}
