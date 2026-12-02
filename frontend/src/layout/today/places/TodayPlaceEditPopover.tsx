import { useActions, useValues } from 'kea'
import { useRef } from 'react'

import { Button, Input, Label, Popover, PopoverContent, Switch, cn } from '@posthog/quill'

import { TODAY_PLACE_ICONS, TodayPlaceIcon, placeItemLabel } from './todayPlaces'
import { todayPlacesLogic } from './todayPlacesLogic'

function IconGrid({ value, onChange }: { value?: string; onChange: (icon: string) => void }): JSX.Element {
    return (
        <div className="-mx-1 grid grid-cols-8 gap-px">
            {Object.keys(TODAY_PLACE_ICONS).map((icon) => (
                <Button
                    key={icon}
                    size="icon"
                    aria-label={icon}
                    aria-pressed={value === icon}
                    onClick={() => onChange(icon)}
                    className={cn(
                        'size-8 rounded-md [&_svg]:size-4',
                        value === icon
                            ? 'bg-[var(--fill-selected)] text-foreground shadow-[inset_0_0_0_1.5px_var(--primary)] hover:bg-[var(--fill-selected)]'
                            : 'text-muted-foreground hover:text-foreground'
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

function SwitchRow({
    label,
    checked,
    onChange,
}: {
    label: string
    checked: boolean
    onChange: (checked: boolean) => void
}): JSX.Element {
    return (
        <label className="flex h-7 cursor-pointer items-center justify-between gap-3 text-sm">
            <span>{label}</span>
            <Switch checked={checked} onCheckedChange={onChange} />
        </label>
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
                        className="w-[17.5rem] p-0"
                        data-attr="today-place-edit"
                        finalFocus={false}
                        onKeyDown={(event) => event.stopPropagation()}
                    >
                        <div className="flex flex-col">
                            <div className="flex flex-col gap-1.5 p-3 pb-2">
                                <Label htmlFor="today-place-name" className="text-xs text-muted-foreground">{item?.kind === 'section' ? 'Section name' : itemId ? 'Name in this place' : 'Name'}</Label>
                                <Input
                                    id="today-place-name"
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
                            </div>
                            {(!item || item.kind === 'link') && (
                                <div className="flex flex-col gap-1.5 px-3 pb-3">
                                    <Label className="text-xs text-muted-foreground">Icon</Label>
                                    <IconGrid
                                        value={item?.kind === 'link' ? item.icon : place.icon}
                                        onChange={(icon) =>
                                            item ? updateItem(placeId, item.id, { icon }) : updatePlace(placeId, { icon })
                                        }
                                    />
                                </div>
                            )}
                            {!item && (
                                <div className="flex flex-col border-t border-[var(--border)] px-3 py-2">
                                    <span className="pb-1 text-xs font-medium text-muted-foreground">Automatic sections</span>
                                    <SwitchRow
                                        label="Pinned"
                                        checked={place.showPinned}
                                        onChange={(checked) => updatePlace(placeId, { showPinned: checked })}
                                    />
                                    <SwitchRow
                                        label="Recents"
                                        checked={place.showRecents}
                                        onChange={(checked) => updatePlace(placeId, { showRecents: checked })}
                                    />
                                    <SwitchRow
                                        label="From all products"
                                        checked={!!place.allProducts}
                                        onChange={(checked) => updatePlace(placeId, { allProducts: checked })}
                                    />
                                </div>
                            )}
                        </div>
                    </PopoverContent>
                </Popover>
            )}
        </>
    )
}
