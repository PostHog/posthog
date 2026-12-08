import { Heading, Text } from '@posthog/quill'

import { MESSAGING_FAILURES_DESCRIPTION } from './emailPreferencesCopy'

export function QuillMessagingFailuresHeading(): JSX.Element {
    return (
        <div className="flex flex-col gap-1">
            <Heading size="sm" render={<h3 className="m-0" />}>
                Messaging failures
            </Heading>
            <Text size="xs" variant="muted" className="m-0">
                {MESSAGING_FAILURES_DESCRIPTION}
            </Text>
        </div>
    )
}
