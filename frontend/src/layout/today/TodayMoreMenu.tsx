import { useActions, useValues } from 'kea'

import { IconEllipsis, IconPlus, IconUndo } from '@posthog/icons'
import {
    DropdownMenu,
    DropdownMenuCheckboxItem,
    DropdownMenuContent,
    DropdownMenuGroup,
    DropdownMenuItem,
    DropdownMenuLabel,
    DropdownMenuSeparator,
    DropdownMenuTrigger,
} from '@posthog/quill'

import { featureFlagLogic } from 'lib/logic/featureFlagLogic'
import { getAppContext } from 'lib/utils/getAppContext'

import { PLACE_SEEDS, TodayPlaceIcon, builtinPlaceAvailable } from './places/todayPlaces'
import { todayPlacesLogic } from './places/todayPlacesLogic'
import { todayDesignChangelogLogic } from './todayDesignChangelogLogic'
import { TodayMoreMenuRow } from './TodayMoreMenuRow'
import { todayRailLayoutLogic } from './todayRailLayoutLogic'
import { TodayRailTile } from './TodayRailTile'
import { TodayRailPane, todayShellLogic } from './todayShellLogic'

/** The panes that do not fit the rail and the ones the person hid from it, plus the way to arrange the rail. */
export function TodayMoreMenu({ overflowPanes }: { overflowPanes: TodayRailPane[] }): JSX.Element {
    const { activePane, railIconOnly } = useValues(todayShellLogic)
    const { hiddenRailPanes, moreMenuOpen } = useValues(todayRailLayoutLogic)
    const { setCustomizeOpen, setMoreMenuOpen } = useActions(todayRailLayoutLogic)
    const { showChangelogAgain } = useActions(todayDesignChangelogLogic)
    const { placesEnabled, places } = useValues(todayPlacesLogic)
    const { featureFlags } = useValues(featureFlagLogic)
    const railSeeds = PLACE_SEEDS.filter(({ builtin }) => builtinPlaceAvailable(builtin, featureFlags))
    const { createPlace, resetPlaces, toggleBuiltinPlace } = useActions(todayPlacesLogic)
    const panes = placesEnabled ? [] : [...overflowPanes, ...hiddenRailPanes]

    return (
        // Its open state lives in the logic, so the design changelog's demo can open it.
        <DropdownMenu open={moreMenuOpen} onOpenChange={setMoreMenuOpen}>
            <DropdownMenuTrigger
                render={
                    <TodayRailTile
                        label="More"
                        icon={<IconEllipsis />}
                        active={moreMenuOpen || panes.includes(activePane)}
                        // pinned: autocapture `data-attr` kept from when this menu was the help menu.
                        dataAttr="help-menu-button"
                        iconOnly={railIconOnly}
                    />
                }
            />
            <DropdownMenuContent side="right" align="end" className="w-72">
                {panes.length > 0 && (
                    <>
                        <DropdownMenuGroup>
                            <DropdownMenuLabel>More</DropdownMenuLabel>
                            {panes.map((pane) => (
                                <TodayMoreMenuRow key={pane} pane={pane} />
                            ))}
                        </DropdownMenuGroup>
                        <DropdownMenuSeparator />
                    </>
                )}
                {placesEnabled ? (
                    <>
                        <DropdownMenuGroup>
                            <DropdownMenuLabel>On the rail</DropdownMenuLabel>
                            {railSeeds.map(({ builtin, name, icon }) => (
                                <DropdownMenuCheckboxItem
                                    key={builtin}
                                    checked={places.some((place) => place.builtin === builtin)}
                                    onCheckedChange={() => toggleBuiltinPlace(builtin)}
                                    data-attr={`today-rail-toggle-${builtin}`}
                                >
                                    <TodayPlaceIcon icon={icon} />
                                    {name}
                                </DropdownMenuCheckboxItem>
                            ))}
                        </DropdownMenuGroup>
                        <DropdownMenuSeparator />
                        <DropdownMenuItem data-attr="today-rail-new-place-menu" onClick={() => createPlace(null)}>
                            <IconPlus />
                            New place
                        </DropdownMenuItem>
                        <DropdownMenuItem data-attr="today-rail-reset-places" onClick={() => resetPlaces()}>
                            <IconUndo />
                            Reset rail to defaults
                        </DropdownMenuItem>
                    </>
                ) : (
                    <DropdownMenuItem data-attr="today-rail-customize" onClick={() => setCustomizeOpen(true)}>
                        Customize navigation
                    </DropdownMenuItem>
                )}
                {getAppContext()?.preflight?.is_debug && (
                    <DropdownMenuItem onClick={showChangelogAgain}>Show design changelog</DropdownMenuItem>
                )}
            </DropdownMenuContent>
        </DropdownMenu>
    )
}
