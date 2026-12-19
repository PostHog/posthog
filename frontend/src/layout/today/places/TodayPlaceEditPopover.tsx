import { useActions, useValues } from 'kea'
import { useRef } from 'react'

import {
    Button,
    Field,
    FieldGroup,
    FieldLabel,
    FieldLegend,
    FieldSeparator,
    FieldSet,
    FieldTitle,
    Input,
    Popover,
    PopoverContent,
    Switch,
    cn,
} from '@posthog/quill'

import { TODAY_PLACE_ICONS, placeHoldsItems, TodayPlaceIcon, placeItemLabel } from './todayPlaces'
import { todayPlacesLogic } from './todayPlacesLogic'

function IconGrid({ value, onChange }: { value?: string; onChange: (icon: string) => void }): JSX.Element {
    return (
        <div role="group" aria-label="Icon" className="-mx-1 grid grid-cols-8 gap-0.5">
            {Object.entries(TODAY_PLACE_ICONS).map(([icon, { label }]) => (
                <Button
                    key={icon}
                    size="icon"
                    aria-label={label}
                    aria-pressed={value === icon}
                    onClick={() => onChange(icon)}
                    className={cn(
                        'text-muted-foreground hover:text-foreground',
                        value === icon && 'bg-fill-selected text-foreground ring-1 ring-primary hover:bg-fill-selected'
                    )}
                >
                    <TodayPlaceIcon icon={icon} />
                </Button>
            ))}
        </div>
    )
}

function headerAnchor(): Element | null {
    return document.querySelector('.TodayShell__sidebar .TodayShell__pane > *')
}

function SwitchField({
    id,
    label,
    checked,
    onChange,
}: {
    id: string
    label: string
    checked: boolean
    onChange: (checked: boolean) => void
}): JSX.Element {
    return (
        <Field orientation="horizontal">
            <FieldLabel htmlFor={id} className="flex-1 font-normal">
                {label}
            </FieldLabel>
            <Switch id={id} size="sm" checked={checked} onCheckedChange={onChange} />
        </Field>
    )
}

export function TodayPlaceEditPopover({ placeId, itemId }: { placeId: string; itemId?: string }): JSX.Element | null {
    const { editTarget, places, activePlace, sidebarVisible } = useValues(todayPlacesLogic)
    const { setEditTarget, updatePlace, updateItem } = useActions(todayPlacesLogic)
    const anchorRef = useRef<HTMLSpanElement>(null)
    const open = editTarget?.placeId === placeId && editTarget.itemId === itemId
    const place = places.find((candidate) => candidate.id === placeId)
    const item = itemId ? place?.items.find((candidate) => candidate.id === itemId) : undefined
    const useHeader = !itemId && activePlace?.id === placeId && sidebarVisible
    const showIcons = !item || item.kind === 'link'
    const showSections = !item && !!place && placeHoldsItems(place)

    return (
        <>
            <span ref={anchorRef} aria-hidden className="pointer-events-none absolute inset-0" />
            {open && place && (
                <Popover
                    open
                    onOpenChange={(next) => {
                        if (!next) {
                            setEditTarget(null)
                            window.setTimeout(() => {
                                const active = document.activeElement
                                if (active instanceof HTMLElement && active.closest('[data-place-tile]')) {
                                    active.blur()
                                }
                            }, 0)
                        }
                    }}
                >
                    <PopoverContent
                        anchor={useHeader ? headerAnchor : anchorRef}
                        side={itemId || useHeader ? 'bottom' : 'right'}
                        align="start"
                        sideOffset={itemId ? 4 : useHeader ? 2 : 10}
                        alignOffset={useHeader ? 8 : 0}
                        className="w-72 p-3"
                        data-attr="today-place-edit"
                        finalFocus={false}
                        onKeyDown={(event) => event.stopPropagation()}
                    >
                        <FieldGroup className="gap-3">
                            <Field>
                                <FieldLabel htmlFor="today-place-name">
                                    {item?.kind === 'section' ? 'Section name' : itemId ? 'Name in this place' : 'Name'}
                                </FieldLabel>
                                <Input
                                    id="today-place-name"
                                    maxLength={120}
                                    size="sm"
                                    autoFocus
                                    defaultValue={item ? placeItemLabel(item) : place.name}
                                    onFocus={(event) => event.currentTarget.select()}
                                    onChange={(event) => {
                                        const value = event.currentTarget.value
                                        if (!item) {
                                            updatePlace(placeId, { name: value || 'Untitled' })
                                        } else if (item.kind === 'section') {
                                            updateItem(placeId, item.id, { label: value || 'Section' })
                                        } else {
                                            updateItem(placeId, item.id, { name: value })
                                        }
                                    }}
                                    onKeyDown={(event) => {
                                        if (event.key === 'Enter') {
                                            event.preventDefault()
                                            setEditTarget(null)
                                        }
                                    }}
                                />
                            </Field>
                            {showIcons && (
                                <Field>
                                    <FieldTitle>Icon</FieldTitle>
                                    <IconGrid
                                        value={item?.kind === 'link' ? item.icon : place.icon}
                                        onChange={(icon) =>
                                            item
                                                ? updateItem(placeId, item.id, { icon })
                                                : updatePlace(placeId, { icon })
                                        }
                                    />
                                </Field>
                            )}
                            {showSections && <FieldSeparator />}
                            {showSections && (
                                <FieldSet className="gap-1.5">
                                    <FieldLegend variant="label">Automatic sections</FieldLegend>
                                    <SwitchField
                                        id="today-place-pinned"
                                        label="Pinned"
                                        checked={place.showPinned}
                                        onChange={(checked) => updatePlace(placeId, { showPinned: checked })}
                                    />
                                    <SwitchField
                                        id="today-place-recents"
                                        label="Recents"
                                        checked={place.showRecents}
                                        onChange={(checked) => updatePlace(placeId, { showRecents: checked })}
                                    />
                                    <SwitchField
                                        id="today-place-all-products"
                                        label="From all products"
                                        checked={!!place.allProducts}
                                        onChange={(checked) => updatePlace(placeId, { allProducts: checked })}
                                    />
                                </FieldSet>
                            )}
                        </FieldGroup>
                    </PopoverContent>
                </Popover>
            )}
        </>
    )
}
