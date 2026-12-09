import { Text } from '@posthog/quill'

import { TZLabel } from 'lib/components/TZLabel'

import { QuillEmptyCell } from './QuillEmptyCell'

export function QuillTimeCell({ time }: { time: string | null | undefined }): JSX.Element {
    if (!time) {
        return <QuillEmptyCell />
    }
    return (
        <Text size="xs" variant="muted" render={<span />}>
            <TZLabel time={time} />
        </Text>
    )
}
