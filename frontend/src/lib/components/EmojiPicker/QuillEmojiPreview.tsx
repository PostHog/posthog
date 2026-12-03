import { useValues } from 'kea'

import { Text } from '@posthog/quill'

import { quillEmojiPickerLogic } from './quillEmojiPickerLogic'

/** The highlighted emoji under the picker's grid. Its own component, so moving the highlight renders only this strip. */
export function QuillEmojiPreview({ pickerKey }: { pickerKey: string }): JSX.Element {
    const { highlighted } = useValues(quillEmojiPickerLogic({ pickerKey }))

    return (
        <div className="flex h-12 shrink-0 items-center gap-2 border-t border-border px-3" aria-hidden>
            {highlighted ? (
                <>
                    <span className="text-3xl leading-none">{highlighted.emoji}</span>
                    <Text size="xs" weight="medium" render={<span />} className="truncate">
                        {highlighted.label}
                    </Text>
                </>
            ) : (
                <Text size="xs" variant="muted" render={<span />}>
                    Use the arrow keys to browse, Enter to pick
                </Text>
            )}
        </div>
    )
}
