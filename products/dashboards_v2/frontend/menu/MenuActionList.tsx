import './MenuActionList.css'

import clsx from 'clsx'
import { useState } from 'react'

import {
    type ContextMenuCheckboxItem,
    type ContextMenuGroup,
    type ContextMenuItem,
    type ContextMenuLabel,
    type ContextMenuRadioGroup,
    type ContextMenuRadioItem,
    type ContextMenuSeparator,
    type ContextMenuSub,
    type ContextMenuSubContent,
    type ContextMenuSubTrigger,
    Button,
    DropdownMenuCheckboxItem,
    DropdownMenuGroup,
    DropdownMenuItem,
    DropdownMenuLabel,
    DropdownMenuRadioGroup,
    DropdownMenuRadioItem,
    DropdownMenuSeparator,
    DropdownMenuSub,
    DropdownMenuSubContent,
    DropdownMenuSubTrigger,
    Input,
    Spinner,
} from '@posthog/quill'

import { MENU_GROUPS, type MenuAction } from './menuAction'

/** Typed as the right-click parts; quill's dropdown parts take the same props. */
export type MenuParts = {
    Group: typeof ContextMenuGroup
    Label: typeof ContextMenuLabel
    Separator: typeof ContextMenuSeparator
    Item: typeof ContextMenuItem
    CheckboxItem: typeof ContextMenuCheckboxItem
    Sub: typeof ContextMenuSub
    SubTrigger: typeof ContextMenuSubTrigger
    SubContent: typeof ContextMenuSubContent
    RadioGroup: typeof ContextMenuRadioGroup
    RadioItem: typeof ContextMenuRadioItem
}

export const DROPDOWN_PARTS: MenuParts = {
    Group: DropdownMenuGroup,
    Label: DropdownMenuLabel,
    Separator: DropdownMenuSeparator,
    Item: DropdownMenuItem,
    CheckboxItem: DropdownMenuCheckboxItem,
    Sub: DropdownMenuSub,
    SubTrigger: DropdownMenuSubTrigger,
    SubContent: DropdownMenuSubContent,
    RadioGroup: DropdownMenuRadioGroup,
    RadioItem: DropdownMenuRadioItem,
}

/** A disabled entry says why under its label, since a tooltip never shows on a touch screen. */
function EntryLabel({ action }: { action: MenuAction }): JSX.Element {
    if (action.icon) {
        return (
            <span className="MenuActionList__icon-label">
                <span className="MenuActionList__icon">{action.icon}</span>
                <EntryLabel action={{ ...action, icon: undefined }} />
            </span>
        )
    }
    if (!action.disabledReason) {
        return <>{action.label}</>
    }
    if (action.loading) {
        return (
            <span className="MenuActionList__loading-label">
                {action.label}
                <Spinner aria-label={action.disabledReason} />
            </span>
        )
    }
    return (
        <span className="MenuActionList__reason-label">
            <span>{action.label}</span>
            <span className="MenuActionList__reason">{action.disabledReason}</span>
        </span>
    )
}

// A menu row has a fixed height, and a disabled entry needs a second line for its reason.
function rowClass(action: MenuAction): string | undefined {
    return action.disabledReason && !action.loading ? 'h-auto py-1' : undefined
}

function sharedReason(actions: MenuAction[]): string | null {
    const reason = actions[0]?.disabledReason ?? null
    return reason !== null && actions.every((a) => a.disabledReason === reason && !a.loading) ? reason : null
}

function sectionsOf(actions: MenuAction[]): { label?: string; actions: MenuAction[] }[] {
    const labels = [...new Set(actions.map((action) => action.section))]
    if (labels.length < 2) {
        return [{ actions }]
    }
    return labels.map((label) => ({ label, actions: actions.filter((action) => action.section === label) }))
}

function RadioChoices({
    choices,
    parts,
    reasonShown,
}: {
    choices: MenuAction[]
    parts: MenuParts
    reasonShown?: boolean
}): JSX.Element {
    const { RadioGroup, RadioItem } = parts
    return (
        <RadioGroup
            value={choices.find((choice) => choice.checked)?.key ?? null}
            onValueChange={(value) => choices.find((choice) => choice.key === value)?.onSelect?.()}
        >
            {choices.map((choice) => (
                <RadioItem
                    key={choice.key}
                    value={choice.key}
                    data-attr={choice.dataAttr}
                    className={reasonShown ? undefined : rowClass(choice)}
                    disabled={!!choice.disabledReason}
                >
                    {reasonShown ? choice.label : <EntryLabel action={choice} />}
                </RadioItem>
            ))}
        </RadioGroup>
    )
}

// The cursor, centering and ring override the menu item's own utilities, so they stay utilities too.
function swatchClass(on: boolean): string {
    return clsx(
        'MenuActionList__swatch cursor-pointer justify-center',
        on
            ? 'outline-2 outline-offset-2 outline-foreground'
            : 'hover:outline-2 hover:outline-offset-2 hover:outline-border'
    )
}

/** Choices of color as a row of swatches. Each says its name to a screen reader and in a tooltip. */
function SwatchRow({
    action,
    choices,
    parts,
}: {
    action: MenuAction
    choices: MenuAction[]
    parts: MenuParts
}): JSX.Element {
    const { Group, Label, Item } = parts
    const custom = action.customColor
    const isCustom = !!custom?.value && !choices.some((choice) => choice.checked)
    const [draft, setDraft] = useState<string | null>(null)
    const validDraft = draft !== null && /^#[0-9a-f]{6}$/i.test(draft)
    const apply = (): void => {
        if (custom && validDraft) {
            custom.onPick(draft)
            setDraft(null)
        }
    }
    const disabled = !!action.disabledReason
    return (
        <Group>
            <Label>{action.label}</Label>
            <div className="MenuActionList__swatches">
                {choices.map((choice) => (
                    <Item
                        key={choice.key}
                        data-attr={choice.dataAttr}
                        aria-label={choice.label}
                        aria-checked={!!choice.checked}
                        role="menuitemradio"
                        disabled={disabled || !!choice.disabledReason}
                        closeOnClick={!choice.keepOpen}
                        onClick={choice.onSelect}
                        title={choice.label}
                        className={clsx(
                            swatchClass(!!choice.checked),
                            choice.swatch === null && 'MenuActionList__swatch--none'
                        )}
                        style={choice.swatch ? { background: choice.swatch } : undefined}
                    />
                ))}
                {custom && (
                    <Item
                        data-attr={`${action.dataAttr}-custom`}
                        aria-label="Custom color"
                        disabled={disabled}
                        closeOnClick={false}
                        onClick={() => setDraft(draft === null ? (custom.value ?? '#1d4aff') : null)}
                        title="Custom color"
                        className={swatchClass(isCustom)}
                        style={{
                            background: isCustom
                                ? custom.value!
                                : 'conic-gradient(red, yellow, lime, cyan, blue, magenta, red)',
                        }}
                    />
                )}
            </div>
            {custom && draft !== null && (
                <form
                    className="MenuActionList__custom-color"
                    // The menu reads letters as a jump to an entry, so typing a hex code stays in the field.
                    onKeyDown={(event) => event.stopPropagation()}
                    onSubmit={(event) => {
                        event.preventDefault()
                        apply()
                    }}
                >
                    <input
                        type="color"
                        aria-label="Pick a color"
                        className="MenuActionList__color-input"
                        value={validDraft ? draft : '#000000'}
                        onChange={(event) => setDraft(event.target.value)}
                    />
                    <Input
                        size="sm"
                        aria-label="Hex color"
                        className="MenuActionList__hex-input"
                        value={draft}
                        onChange={(event) => setDraft(event.target.value)}
                    />
                    <Button
                        type="submit"
                        size="sm"
                        variant="primary"
                        disabledReason={validDraft ? undefined : 'Enter a hex color, such as #1d4aff'}
                    >
                        Apply
                    </Button>
                </form>
            )}
        </Group>
    )
}

function MenuEntry({ action, parts }: { action: MenuAction; parts: MenuParts }): JSX.Element {
    const { Group, Label, Separator, Item, CheckboxItem, Sub, SubTrigger, SubContent } = parts
    if (action.inlineForm) {
        return (
            <Group>
                <Label>{action.label}</Label>
                {/* The menu reads letters as a jump to an entry, so typing stays in the form. Escape still closes it. */}
                <div
                    className="MenuActionList__form"
                    onKeyDown={(event) => event.key !== 'Escape' && event.stopPropagation()}
                >
                    {action.inlineForm}
                </div>
            </Group>
        )
    }
    if (action.submenu && action.choice && action.submenu.every((choice) => choice.swatch !== undefined)) {
        return <SwatchRow action={action} choices={action.submenu} parts={parts} />
    }
    if (action.submenu && action.choice) {
        return (
            <Sub>
                <SubTrigger data-attr={action.dataAttr} className={rowClass(action)} disabled={!!action.disabledReason}>
                    <EntryLabel action={action} />
                </SubTrigger>
                <SubContent>
                    {sectionsOf(action.submenu).map((section, index) => (
                        <Group key={section.label ?? index}>
                            {section.label && <Label>{section.label}</Label>}
                            <RadioChoices choices={section.actions} parts={parts} />
                        </Group>
                    ))}
                </SubContent>
            </Sub>
        )
    }
    if (action.submenu) {
        const seenReasons = new Set<string>()
        return (
            <Sub>
                <SubTrigger data-attr={action.dataAttr} className={rowClass(action)} disabled={!!action.disabledReason}>
                    <EntryLabel action={action} />
                </SubTrigger>
                <SubContent>
                    {sectionsOf(action.submenu).map((section, index) => {
                        const reason = sharedReason(section.actions)
                        // Said once for the whole submenu, under the first section it disables.
                        const firstWithReason = reason !== null && !seenReasons.has(reason)
                        if (reason !== null) {
                            seenReasons.add(reason)
                        }
                        return (
                            <Group key={section.label ?? index}>
                                {index > 0 && <Separator />}
                                {section.label && <Label>{section.label}</Label>}
                                {firstWithReason && <div className="MenuActionList__section-reason">{reason}</div>}
                                {section.actions.every((child) => child.exclusive) ? (
                                    <RadioChoices
                                        choices={section.actions}
                                        parts={parts}
                                        reasonShown={reason !== null}
                                    />
                                ) : (
                                    section.actions.map((child) => (
                                        <MenuEntry key={child.key} action={child} parts={parts} />
                                    ))
                                )}
                            </Group>
                        )
                    })}
                </SubContent>
            </Sub>
        )
    }
    if (action.checked !== undefined) {
        return (
            <CheckboxItem
                data-attr={action.dataAttr}
                className={rowClass(action)}
                checked={action.checked}
                disabled={!!action.disabledReason}
                onCheckedChange={() => action.onSelect?.()}
            >
                <EntryLabel action={action} />
            </CheckboxItem>
        )
    }
    return (
        <Item
            data-attr={action.dataAttr}
            className={rowClass(action)}
            variant={action.destructive ? 'destructive' : 'default'}
            disabled={!!action.disabledReason}
            closeOnClick={!action.keepOpen}
            onClick={action.onSelect}
        >
            <EntryLabel action={action} />
        </Item>
    )
}

function menuGroups(actions: MenuAction[]): { key: string; label?: string; actions: MenuAction[] }[] {
    const groups = [
        { key: 'actions', label: 'Actions', actions: actions.filter((action) => !action.group && !action.destructive) },
        ...MENU_GROUPS.map(({ group, label }) => ({
            key: group,
            label,
            actions: actions.filter((action) => action.group === group),
        })),
        { key: 'destructive', actions: actions.filter((action) => action.destructive) },
    ]
    const shown = groups.filter((group) => group.actions.length > 0)
    // A lone "Actions" heading names nothing the menu's entries don't already say.
    return shown.length === 1 && shown[0].key === 'actions' ? [{ ...shown[0], label: undefined }] : shown
}

export function MenuActionList({ actions, parts }: { actions: MenuAction[]; parts: MenuParts }): JSX.Element {
    const { Group, Label, Separator } = parts
    return (
        <>
            {menuGroups(actions).map((group, index) => (
                <Group key={group.key}>
                    {index > 0 && <Separator />}
                    {group.label && <Label>{group.label}</Label>}
                    {group.actions.map((action) => (
                        <MenuEntry key={action.key} action={action} parts={parts} />
                    ))}
                </Group>
            ))}
        </>
    )
}
