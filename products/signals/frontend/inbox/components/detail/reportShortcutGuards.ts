export function isTyping(target: EventTarget | null): boolean {
    return (
        target instanceof HTMLElement && (target.isContentEditable || /^(INPUT|TEXTAREA|SELECT)$/.test(target.tagName))
    )
}

/** Whether a popup holds the keyboard. A sidebar's always-open list, or a hidden one, does not count. */
export function overlayOpen(): boolean {
    return Array.from(
        document.querySelectorAll('[role="dialog"], [role="alertdialog"], [role="menu"], [role="listbox"]')
    ).some((element) => !element.closest('aside, [inert], [aria-hidden="true"]'))
}
