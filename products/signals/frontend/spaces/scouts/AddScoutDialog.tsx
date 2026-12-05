import { useActions, useValues } from 'kea'
import { ChangeEvent, FormEvent } from 'react'

import { IconSearch } from '@posthog/icons'
import {
    Badge,
    Button,
    Callout,
    CalloutContent,
    CalloutDescription,
    CalloutIcon,
    Card,
    CardGroup,
    Checkbox,
    Credenza,
    CredenzaBody,
    CredenzaClose,
    CredenzaContent,
    CredenzaDescription,
    CredenzaFooter,
    CredenzaHeader,
    CredenzaTitle,
    InputGroup,
    InputGroupAddon,
    InputGroupInput,
    InputGroupText,
    Skeleton,
    Text,
} from '@posthog/quill'

import { LinkPrimitive } from 'lib/lemon-ui/Link'
import { urls } from 'scenes/urls'

import type { SignalScoutConfigApi, SpaceApi } from 'products/signals/frontend/generated/api.schemas'

import { scoutCadenceLabel } from '../../inbox/utils/scoutGroups'
import { scoutDisplayName } from '../../inbox/utils/scoutRunsWindow'
import type { SpaceId } from '../spaceTypes'
import { MAX_SCOUTS_PER_ADD_REQUEST, spaceScoutsLogic } from './spaceScoutsLogic'
import { scoutRowStatus } from './spaceScoutsUtils'

export interface AddScoutDialogProps {
    spaceId: SpaceId
}

interface SelectableScoutRowProps {
    scout: SignalScoutConfigApi
    currentSpace: SpaceApi | null
    selected: boolean
    disabledReason: string | undefined
    onToggle: (scoutId: string) => void
}

function SelectableScoutRow({
    scout,
    currentSpace,
    selected,
    disabledReason,
    onToggle,
}: SelectableScoutRowProps): JSX.Element {
    const name = scoutDisplayName(scout)
    const status = scoutRowStatus(scout, undefined, new Date())
    const cadence = scoutCadenceLabel(scout)
    const checkboxId = `signals-space-add-scout-${scout.id}`

    return (
        <Card size="sm" className="p-0">
            <label
                htmlFor={checkboxId}
                className="flex cursor-pointer items-start gap-3 px-3 py-2.5 transition-colors hover:bg-fill-hover"
                data-attr="inbox-space-add-scout-option"
            >
                <span className="pt-0.5">
                    <Checkbox
                        id={checkboxId}
                        checked={selected}
                        disabledReason={disabledReason}
                        onCheckedChange={() => onToggle(scout.id)}
                        data-attr="inbox-space-add-scout-checkbox"
                    />
                </span>
                <span className="flex min-w-0 flex-1 flex-col gap-0.5">
                    <span className="flex min-w-0 flex-wrap items-center gap-2">
                        <Text
                            size="sm"
                            weight="medium"
                            render={<span />}
                            className="min-w-0 truncate text-card-foreground"
                        >
                            {name}
                        </Text>
                        <Badge variant={status.variant}>{status.label}</Badge>
                    </span>
                    <Text size="xs" variant="muted" render={<span />} className="truncate">
                        {currentSpace ? `${cadence} · Currently in ${currentSpace.name}` : cadence}
                    </Text>
                </span>
            </label>
        </Card>
    )
}

export function AddScoutDialog({ spaceId }: AddScoutDialogProps): JSX.Element {
    const logic = spaceScoutsLogic({ spaceId })
    const {
        addDialogOpen,
        addDialogLoading,
        addDialogSpacesUnavailable,
        addDialogUnavailable,
        addSearch,
        selectedScoutIds,
        addingScouts,
        addError,
        visibleProjectScouts,
        allProjectScoutsUnavailable,
        addableScouts,
        hasAddableScouts,
    } = useValues(logic)
    const { closeAddDialog, retryAddDialog, setAddSearch, toggleScoutSelection, submitAddScouts } = useActions(logic)

    const selectionCount = selectedScoutIds.length
    const atSelectionLimit = selectionCount >= MAX_SCOUTS_PER_ADD_REQUEST
    const hasMatches = addableScouts.unassigned.length > 0 || addableScouts.inOtherSpaces.length > 0

    const handleSubmit = (event: FormEvent<HTMLFormElement>): void => {
        event.preventDefault()
        submitAddScouts()
    }

    const rowDisabledReason = (scoutId: string): string | undefined => {
        if (addingScouts) {
            return 'Adding scouts'
        }
        if (atSelectionLimit && !selectedScoutIds.includes(scoutId)) {
            return `Add up to ${MAX_SCOUTS_PER_ADD_REQUEST} scouts at once`
        }
        return undefined
    }

    return (
        <Credenza
            open={addDialogOpen}
            onOpenChange={(open: boolean) => {
                if (!open && !addingScouts) {
                    closeAddDialog()
                }
            }}
            disablePointerDismissal={addingScouts}
        >
            <CredenzaContent>
                <form onSubmit={handleSubmit} className="flex min-h-0 flex-1 flex-col">
                    <CredenzaHeader>
                        <CredenzaTitle>Add scouts</CredenzaTitle>
                        <CredenzaDescription>
                            Choose scouts to run in this space. A scout runs in at most one space, so adding one from
                            another space moves it here.
                        </CredenzaDescription>
                    </CredenzaHeader>
                    <CredenzaBody>
                        <div className="flex flex-col gap-3">
                            {addError && (
                                <Callout tone="destructive" role="alert" data-attr="inbox-space-add-scouts-error">
                                    <CalloutIcon />
                                    <CalloutContent>
                                        <CalloutDescription>{addError}</CalloutDescription>
                                    </CalloutContent>
                                </Callout>
                            )}

                            {addDialogLoading ? (
                                <div className="flex flex-col gap-2" aria-busy="true" aria-label="Loading scouts">
                                    {[0, 1, 2].map((index) => (
                                        <Skeleton key={index} className="h-12 w-full rounded-md" />
                                    ))}
                                </div>
                            ) : addDialogUnavailable ? (
                                <div
                                    className="flex flex-col items-start gap-2 py-2"
                                    data-attr="inbox-space-add-scouts-load-error"
                                >
                                    <Text size="xs" variant="destructive" render={<p className="m-0" />}>
                                        {allProjectScoutsUnavailable && addDialogSpacesUnavailable
                                            ? 'Couldn’t load scouts or spaces. Check your connection and try again.'
                                            : addDialogSpacesUnavailable
                                              ? 'Couldn’t load the project’s spaces. Check your connection and try again.'
                                              : 'Couldn’t load the project’s scouts. Check your connection and try again.'}
                                    </Text>
                                    <Button
                                        type="button"
                                        variant="outline"
                                        size="sm"
                                        onClick={() => retryAddDialog()}
                                        data-attr="inbox-space-add-scouts-retry"
                                    >
                                        Try again
                                    </Button>
                                </div>
                            ) : !hasAddableScouts ? (
                                <div className="flex flex-col items-start gap-2 py-2">
                                    <Text size="xs" variant="muted" render={<p className="m-0" />}>
                                        {visibleProjectScouts && visibleProjectScouts.length > 0
                                            ? 'Every scout in this project is already in this space.'
                                            : 'No scouts in this project yet.'}
                                    </Text>
                                    {(!visibleProjectScouts || visibleProjectScouts.length === 0) && (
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
                            ) : (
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
                                            value={addSearch}
                                            disabledReason={addingScouts ? 'Adding scouts' : undefined}
                                            onChange={(event: ChangeEvent<HTMLInputElement>) =>
                                                setAddSearch(event.target.value)
                                            }
                                            data-attr="inbox-space-add-scouts-search"
                                        />
                                    </InputGroup>

                                    {!hasMatches ? (
                                        <Text size="xs" variant="muted" render={<p className="m-0 py-2" />}>
                                            No scouts match “{addSearch.trim()}”. Try another search.
                                        </Text>
                                    ) : (
                                        <div className="flex flex-col gap-4">
                                            {addableScouts.unassigned.length > 0 && (
                                                <section
                                                    className="flex flex-col gap-1.5"
                                                    aria-label="Project-wide scouts"
                                                    data-attr="inbox-space-add-scouts-unassigned"
                                                >
                                                    <Text
                                                        size="xs"
                                                        weight="medium"
                                                        variant="muted"
                                                        render={<p className="m-0" />}
                                                    >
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
                                                                onToggle={toggleScoutSelection}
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
                                                        <Text
                                                            size="xs"
                                                            weight="medium"
                                                            variant="muted"
                                                            render={<p className="m-0" />}
                                                        >
                                                            In another space
                                                        </Text>
                                                        <Text size="xs" variant="muted" render={<p className="m-0" />}>
                                                            Adding one of these scouts moves it out of its current
                                                            space.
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
                                                                onToggle={toggleScoutSelection}
                                                            />
                                                        ))}
                                                    </CardGroup>
                                                </section>
                                            )}
                                        </div>
                                    )}
                                </>
                            )}
                        </div>
                    </CredenzaBody>
                    <CredenzaFooter>
                        <CredenzaClose
                            render={
                                <Button
                                    type="button"
                                    variant="outline"
                                    disabledReason={addingScouts ? 'Adding scouts' : undefined}
                                    data-attr="inbox-space-add-scouts-cancel"
                                />
                            }
                        >
                            Cancel
                        </CredenzaClose>
                        <Button
                            type="submit"
                            variant="primary"
                            loading={addingScouts}
                            disabledReason={
                                addDialogLoading
                                    ? 'Loading scouts'
                                    : addDialogUnavailable
                                      ? 'Could not load scouts'
                                      : selectionCount === 0
                                        ? 'Select at least one scout'
                                        : undefined
                            }
                            data-attr="inbox-space-add-scouts-submit"
                        >
                            {selectionCount > 1 ? `Add ${selectionCount} scouts` : 'Add scout'}
                        </Button>
                    </CredenzaFooter>
                </form>
            </CredenzaContent>
        </Credenza>
    )
}
