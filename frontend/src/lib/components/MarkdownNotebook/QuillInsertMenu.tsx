import clsx from 'clsx'

import { Badge, Highlight, ItemContent, ItemMedia, ItemMenuItem, ItemTitle, MenuLabel, Text } from '@posthog/quill'

import type { InsertCommandLabelMatch, InsertMenuView } from './InsertMenu'

export function QuillInsertMenu({ id, view }: { id?: string; view: InsertMenuView }): JSX.Element {
    return (
        <div
            data-quill
            className={clsx(view.className, 'flex flex-col gap-1 scroll-mask-y-4 scroll-py-4')}
            contentEditable={false}
            style={view.style}
            id={id}
            role="listbox"
            aria-label="Insert block"
        >
            {/* Focus stays in the editor while the menu is open, so screen readers may miss the
                aria-activedescendant change — announce the selection explicitly. */}
            <div className="sr-only" aria-live="polite">
                {view.announcement}
            </div>
            {view.groups.map(({ category, options }) => (
                <div key={category} role="group" aria-label={category} className="flex flex-col gap-px">
                    <MenuLabel aria-hidden="true">{category}</MenuLabel>
                    {options.map(({ command, optionId, isSelected, labelMatch }) => (
                        <ItemMenuItem
                            key={command.key}
                            ref={isSelected ? view.selectedItemRef : null}
                            size="xs"
                            id={optionId}
                            role="option"
                            aria-selected={isSelected}
                            // Keys stay in the editor, so the row they act on is marked by hand.
                            data-highlighted={isSelected ? '' : undefined}
                            disabled={command.disabled}
                            type="button"
                            // Item's xs padding is sized for standalone cards; a menu row matches DropdownMenu's row height.
                            className="min-h-7 gap-2 px-2 py-0 disabled:pointer-events-none disabled:opacity-50"
                            onClick={() => view.runCommand(command)}
                        >
                            {command.icon ? <ItemMedia variant="icon">{command.icon}</ItemMedia> : null}
                            <ItemContent variant="menuItem">
                                <ItemTitle>
                                    <span>{renderLabel(command.label, labelMatch)}</span>
                                </ItemTitle>
                            </ItemContent>
                            {command.badge ? <Badge>{command.badge}</Badge> : null}
                        </ItemMenuItem>
                    ))}
                </div>
            ))}
            {!view.groups.length ? (
                <Text size="sm" variant="muted" className="px-2 py-1.5">
                    No components found
                </Text>
            ) : null}
        </div>
    )
}

function renderLabel(label: string, labelMatch: InsertCommandLabelMatch | null): JSX.Element | string {
    if (!labelMatch) {
        return label
    }

    return (
        <>
            {labelMatch.before}
            <Highlight color="yellow">{labelMatch.match}</Highlight>
            {labelMatch.after}
        </>
    )
}
