import { Text } from '@posthog/quill'

export function QuillEmptyCell(): JSX.Element {
    return (
        <Text size="xs" variant="muted">
            –
        </Text>
    )
}
