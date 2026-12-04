import { Text } from '@posthog/quill'

import { TZLabel } from 'lib/components/TZLabel'

export function QuillOptionalTime({ time }: { time: string | null }): JSX.Element {
    return time ? (
        <TZLabel time={time} />
    ) : (
        <Text size="xs" variant="muted" render={<span />}>
            Never
        </Text>
    )
}
