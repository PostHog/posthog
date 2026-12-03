import { type KeyboardEvent } from 'react'

/**
 * For a search field inside a quill menu. A menu treats typed letters as jumps to a matching item, which would steal
 * keys from the field. Arrow down and escape still reach the menu, so the list stays reachable and the menu closes.
 */
export function keepTypingInField(event: KeyboardEvent<HTMLInputElement>): void {
    if (event.key !== 'ArrowDown' && event.key !== 'Escape') {
        event.stopPropagation()
    }
}
