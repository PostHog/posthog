import { KeyboardEvent } from 'react'

/** Adds the destination when Enter is pressed in one of its inputs, without submitting the surrounding form. */
export function addDestinationOnEnter(
    event: KeyboardEvent<HTMLInputElement>,
    add: { onClick: () => void; disabledReason?: string }
): void {
    if (event.nativeEvent.isComposing) {
        event.stopPropagation()
        return
    }
    event.preventDefault()
    event.stopPropagation()
    if (!add.disabledReason) {
        add.onClick()
    }
}
