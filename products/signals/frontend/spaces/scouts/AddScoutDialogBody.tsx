import { ChangeEvent } from 'react'

import { IconSearch } from '@posthog/icons'
import {
    Button,
    CardGroup,
    InputGroup,
    InputGroupAddon,
    InputGroupInput,
    InputGroupText,
    Skeleton,
    Text,
} from '@posthog/quill'

import { LinkPrimitive } from 'lib/lemon-ui/Link'
import { urls } from 'scenes/urls'

import { SelectableScoutRow } from './SelectableScoutRow'
import type { AddableScoutsPartition } from './spaceScoutsUtils'

export interface AddScoutDialogBodyProps {
    loading: boolean
    unavailable: boolean
    allProjectScoutsUnavailable: boolean
    spacesUnavailable: boolean
    hasAddableScouts: boolean
    hasVisibleProjectScouts: boolean
    addableScouts: AddableScoutsPartition
    search: string
    selectedScoutIds: string[]
    addingScouts: boolean
    rowDisabledReason: (scoutId: string) => string | undefined
    onRetry: () => void
    onSearchChange: (search: string) => void
    onToggleScout: (scoutId: string) => void
}

function addScoutDialogUnavailableMessage(
    allProjectScoutsUnavailable: boolean,
    addDialogSpacesUnavailable: boolean
): string {
    if (allProjectScoutsUnavailable && addDialogSpacesUnavailable) {
        return 'Couldn’t load scouts or spaces. Check your connection and try again.'
    }
    if (addDialogSpacesUnavailable) {
        return 'Couldn’t load the project’s spaces. Check your connection and try again.'
    }
    return 'Couldn’t load the project’s scouts. Check your connection and try again.'
}

export function AddScoutDialogBody({
    loading,
    unavailable,
    allProjectScoutsUnavailable,
    spacesUnavailable,
    hasAddableScouts,
    hasVisibleProjectScouts,
    addableScouts,
    search,
    selectedScoutIds,
    addingScouts,
    rowDisabledReason,
    onRetry,
    onSearchChange,
    onToggleScout,
}: AddScoutDialogBodyProps): JSX.Element {
    if (loading) {
        return (
            <div className="flex flex-col gap-2" aria-busy="true" aria-label="Loading scouts">
                {[0, 1, 2].map((index) => (
                    <Skeleton key={index} className="h-12 w-full rounded-md" />
                ))}
            </div>
        )
    }

    if (unavailable) {
        return (
            <div className="flex flex-col items-start gap-2 py-2" data-attr="inbox-space-add-scouts-load-error">
                <Text size="xs" variant="destructive" render={<p className="m-0" />}>
                    {addScoutDialogUnavailableMessage(allProjectScoutsUnavailable, spacesUnavailable)}
                </Text>
                <Button
                    type="button"
                    variant="outline"
                    size="sm"
                    onClick={onRetry}
                    data-attr="inbox-space-add-scouts-retry"
                >
                    Try again
                </Button>
            </div>
        )
    }

    if (!hasAddableScouts) {
        return (
            <div className="flex flex-col items-start gap-2 py-2">
                <Text size="xs" variant="muted" render={<p className="m-0" />}>
                    {hasVisibleProjectScouts
                        ? 'Every scout in this project is already in this space.'
                        : 'No scouts in this project yet.'}
                </Text>
                {!hasVisibleProjectScouts && (
                    <Button
                        type="button"
                        variant="outline"
                        size="sm"
                        nativeButton={false}
                        render={<LinkPrimitive to={urls.inbox('scouts')} />}
                        data-attr="inbox-space-add-scouts-open-roster"
                    >
                        Open Scouts
                    </Button>
                )}
            </div>
        )
    }

    const hasMatches = addableScouts.unassigned.length + addableScouts.inOtherSpaces.length > 0

    return (
        <>
            <InputGroup size="sm">
                <InputGroupAddon align="inline-start">
                    <InputGroupText>
                        <IconSearch />
                    </InputGroupText>
                </InputGroupAddon>
                <InputGroupInput
                    type="search"
                    placeholder="Search scouts"
                    aria-label="Search scouts"
                    value={search}
                    disabledReason={addingScouts ? 'Adding scouts' : undefined}
                    onChange={(event: ChangeEvent<HTMLInputElement>) => onSearchChange(event.target.value)}
                    data-attr="inbox-space-add-scouts-search"
                />
            </InputGroup>

            {!hasMatches ? (
                <Text size="xs" variant="muted" render={<p className="m-0 py-2" />}>
                    No scouts match “{search.trim()}”. Try another search.
                </Text>
            ) : (
                <div className="flex flex-col gap-4">
                    {addableScouts.unassigned.length > 0 && (
                        <section
                            className="flex flex-col gap-1.5"
                            aria-label="Project-wide scouts"
                            data-attr="inbox-space-add-scouts-unassigned"
                        >
                            <Text size="xs" weight="medium" variant="muted" render={<p className="m-0" />}>
                                Not in a space
                            </Text>
                            <CardGroup>
                                {addableScouts.unassigned.map((scout) => (
                                    <SelectableScoutRow
                                        key={scout.id}
                                        scout={scout}
                                        currentSpace={null}
                                        selected={selectedScoutIds.includes(scout.id)}
                                        disabledReason={rowDisabledReason(scout.id)}
                                        onToggle={onToggleScout}
                                    />
                                ))}
                            </CardGroup>
                        </section>
                    )}

                    {addableScouts.inOtherSpaces.length > 0 && (
                        <section
                            className="flex flex-col gap-1.5"
                            aria-label="Scouts in another space"
                            data-attr="inbox-space-add-scouts-other-spaces"
                        >
                            <div className="flex flex-col gap-0.5">
                                <Text size="xs" weight="medium" variant="muted" render={<p className="m-0" />}>
                                    In another space
                                </Text>
                                <Text size="xs" variant="muted" render={<p className="m-0" />}>
                                    Adding one of these scouts moves it out of its current space.
                                </Text>
                            </div>
                            <CardGroup>
                                {addableScouts.inOtherSpaces.map(({ scout, space }) => (
                                    <SelectableScoutRow
                                        key={scout.id}
                                        scout={scout}
                                        currentSpace={space}
                                        selected={selectedScoutIds.includes(scout.id)}
                                        disabledReason={rowDisabledReason(scout.id)}
                                        onToggle={onToggleScout}
                                    />
                                ))}
                            </CardGroup>
                        </section>
                    )}
                </div>
            )}
        </>
    )
}
