import { useActions, useValues } from 'kea'
import { useRef } from 'react'

import { Button, Input, Label, Popover, PopoverContent, Switch, cn } from '@posthog/quill'

import { TODAY_PLACE_ICONS, TodayPlaceIcon, placeItemLabel } from './todayPlaces'
import { todayPlacesLogic } from './todayPlacesLogic'

function IconGrid({ value, onChange }: { value?: string; onChange: (icon: string) => void }): JSX.Element {
    return (
        <div className="grid grid-cols-8 gap-0.5">
            {Object.keys(TODAY_PLACE_ICONS).map((icon) => (
                <Button
                    key={icon}
                    size="icon"
                    variant={value === icon ? 'primary' : 'default'}
                    aria-label={icon}
                    aria-pressed={value === icon}
                    onClick={() => onChange(icon)}
                    className={cn('size-7 [&_svg]:size-4', value !== icon && 'text-muted-foreground')}
                >
                    <TodayPlaceIcon icon={icon} />
                </Button>
            ))}
        </div>
    )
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
        <label className="flex cursor-pointer items-center justify-between gap-3 py-1 text-sm">
            <span>{label}</span>
            <Switch checked={checked} onCheckedChange={onChange} />
        </label>
    )
}

export function TodayPlaceEditPopover({ placeId, itemId }: { placeId: string; itemId?: string }): JSX.Element | null {
    const { editTarget, places } = useValues(todayPlacesLogic)
    const { setEditTarget, updatePlace, updateItem } = useActions(todayPlacesLogic)
    const anchorRef = useRef<HTMLSpanElement>(null)
    const open = editTarget?.placeId === placeId && editTarget.itemId === itemId
    const place = places.find((candidate) => candidate.id === placeId)
    const item = itemId ? place?.items.find((candidate) => candidate.id === itemId) : undefined

    return (
        <>
            <span ref={anchorRef} aria-hidden className="pointer-events-none absolute inset-0" />
            {open && place && (
                <Popover open onOpenChange={(next) => !next && setEditTarget(null)}>
                    <PopoverContent
                        anchor={anchorRef}
                        side={itemId ? 'bottom' : 'right'}
                        align="start"
                        sideOffset={itemId ? 4 : 10}
                        className="w-72 p-3"
                        data-attr="today-place-edit"
                        onKeyDown={(event) => event.stopPropagation()}
                    >
                        <div className="flex flex-col gap-3">
                            <div className="flex flex-col gap-1.5">
                                <Label htmlFor="today-place-name">{item?.kind === 'section' ? 'Section name' : itemId ? 'Name in this place' : 'Name'}</Label>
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
                                <div className="flex flex-col gap-1.5">
                                    <Label>Icon</Label>
                                    <IconGrid
                                        value={item?.kind === 'link' ? item.icon : place.icon}
                                        onChange={(icon) =>
                                            item ? updateItem(placeId, item.id, { icon }) : updatePlace(placeId, { icon })
                                        }
                                    />
                                </div>
                            )}
                            {!item && (
                                <div className="flex flex-col border-t border-[var(--border)] pt-2">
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
                                        label="Include all products"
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
