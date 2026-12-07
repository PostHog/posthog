import { useEffect, useMemo } from 'react'

import type { TicketChannel, TicketStatus } from '../../types'

export const SEND_MENU_DIGITS = ['1', '2', '3', '4', '5', '6', '7', '8', '9'] as const

export type SendMenuStatusOption = { value: TicketStatus; statusLabel: string }

const NO_STATUS_OPTIONS: SendMenuStatusOption[] = []

export interface SendMenuProps {
    visible: boolean
    onVisibilityChange: (visible: boolean) => void
    onSend: (statusAfterSend?: TicketStatus) => void
    onCancel: () => void
    composerRef: React.RefObject<HTMLElement>
    verb: string
    isPrivate: boolean
    channel?: TicketChannel
    audience?: string
    statusLabel?: string
    statusOptions?: SendMenuStatusOption[]
    disabledReason?: string | JSX.Element
    loading: boolean
}

/**
 * While the send menu is open: Enter sends, Escape goes back to the editor, and a digit sends and sets that status.
 * Both send menus use it, and render the status choices it returns, one per digit. The menu's popup carries the
 * `SendMenu` class, so the keys work inside it too.
 */
export function useSendMenuShortcuts({
    visible,
    statusOptions = NO_STATUS_OPTIONS,
    onSend,
    onCancel,
    composerRef,
}: Pick<SendMenuProps, 'visible' | 'statusOptions' | 'onSend' | 'onCancel' | 'composerRef'>): SendMenuStatusOption[] {
    const choices = useMemo(() => statusOptions.slice(0, SEND_MENU_DIGITS.length), [statusOptions])
    // Capture phase, so the keys never reach the editor while the menu is open (Enter would add a line).
    useEffect(() => {
        if (!visible) {
            return
        }
        const onKeyDown = (e: KeyboardEvent): void => {
            // Keys confirm or move inside an IME composition, so leave them to the editor. Safari reports 229.
            if (e.metaKey || e.ctrlKey || e.altKey || e.isComposing || e.keyCode === 229) {
                return
            }
            const target = e.target as HTMLElement
            const inMenu = !!target.closest('.SendMenu')
            // Another focused control, like a ticket sidebar field, keeps its own keys.
            if (!inMenu && target !== document.body && !composerRef.current?.contains(target)) {
                return
            }
            if (e.key === 'Enter') {
                // A focused row inside the menu answers to Enter itself.
                if (inMenu && target.closest('button, a, [role="menuitem"]')) {
                    return
                }
                e.preventDefault()
                e.stopPropagation()
                onSend()
                return
            }
            if (e.key === 'Escape') {
                e.preventDefault()
                e.stopPropagation()
                onCancel()
                return
            }
            const index = SEND_MENU_DIGITS.indexOf(e.key as (typeof SEND_MENU_DIGITS)[number])
            if (index !== -1 && choices[index]) {
                e.preventDefault()
                e.stopPropagation()
                onSend(choices[index].value)
            }
        }
        document.addEventListener('keydown', onKeyDown, true)
        return () => document.removeEventListener('keydown', onKeyDown, true)
    }, [visible, onSend, onCancel, choices, composerRef])

    return choices
}
