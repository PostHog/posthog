import './FieldSearch.css'

import { type ReactNode, useState } from 'react'

import {
    Autocomplete,
    AutocompleteCollection,
    AutocompleteGroup,
    AutocompleteInput,
    AutocompleteItem,
    AutocompleteLabel,
    AutocompleteList,
    AutocompleteStatus,
    Button,
} from '@posthog/quill'

import { type OptionsLoader, useSearchedOptions } from './useSearchedOptions'

export type FieldOption = {
    key: string
    label: string
    id?: string
}

export type FieldSearchProps<Option extends FieldOption> = {
    load: OptionsLoader<Option>
    onPick: (option: Option) => void
    placeholder?: string
    controls?: ReactNode
    filterOption?: (option: Option) => boolean
    groupOf?: (option: Option) => string
}

type OptionGroup<Option> = { label: string; items: Option[] }

function statusText(loading: boolean, count: number): string | null {
    if (loading) {
        return 'Loading…'
    }
    return count === 0 ? 'Nothing matches' : null
}

function grouped<Option>(options: Option[], groupOf: (option: Option) => string): OptionGroup<Option>[] {
    const groups = new Map<string, Option[]>()
    for (const option of options) {
        const label = groupOf(option)
        groups.set(label, [...(groups.get(label) ?? []), option])
    }
    return [...groups].map(([label, items]) => ({ label, items }))
}

export function FieldSearch<Option extends FieldOption>({
    load,
    onPick,
    placeholder = 'Search fields',
    controls,
    filterOption,
    groupOf,
}: FieldSearchProps<Option>): JSX.Element {
    const [search, setSearch] = useState('')
    const { options, loading, failed, retry } = useSearchedOptions(load, search)
    const visibleOptions = filterOption ? options.filter(filterOption) : options
    const [highlighted, setHighlighted] = useState<Option | undefined>()

    const renderOption = (option: Option): JSX.Element => (
        <AutocompleteItem
            key={option.id ?? option.key}
            value={option}
            title={option.key}
            onClick={() => onPick(option)}
            data-attr="dashboard-v2-field-option"
        >
            <span className="FieldSearch__label">{option.label}</span>
            {option.label !== option.key && <span className="FieldSearch__key">{option.key}</span>}
        </AutocompleteItem>
    )

    return (
        <div className="FieldSearch">
            <Autocomplete
                inline
                mode="none"
                items={groupOf ? grouped(visibleOptions, groupOf) : visibleOptions}
                value={search}
                onValueChange={setSearch}
                itemToStringValue={(option: Option) => option.label}
                onItemHighlighted={(option: Option | undefined) => setHighlighted(option)}
            >
                <AutocompleteInput
                    placeholder={placeholder}
                    autoFocus
                    onKeyDown={(event) => {
                        // Enter on a highlighted row already clicks it, so picking it here too would add it twice.
                        if (event.key !== 'Enter' || (highlighted && visibleOptions.includes(highlighted))) {
                            return
                        }
                        // With nothing highlighted, Enter takes the top match, as typing a name then Enter expects.
                        if (visibleOptions[0]) {
                            event.preventDefault()
                            onPick(visibleOptions[0])
                        }
                    }}
                />
                {controls}
                {failed ? (
                    <div className="FieldSearch__failed">
                        Couldn't load fields.
                        <Button size="sm" variant="outline" onClick={retry} data-attr="dashboard-v2-field-search-retry">
                            Try again
                        </Button>
                    </div>
                ) : (
                    <AutocompleteStatus>{(count) => statusText(loading, count)}</AutocompleteStatus>
                )}
                <AutocompleteList className="FieldSearch__list">
                    {groupOf
                        ? (group: OptionGroup<Option>) => (
                              <AutocompleteGroup key={group.label} items={group.items}>
                                  <AutocompleteLabel>{group.label}</AutocompleteLabel>
                                  <AutocompleteCollection>{renderOption}</AutocompleteCollection>
                              </AutocompleteGroup>
                          )
                        : renderOption}
                </AutocompleteList>
            </Autocomplete>
        </div>
    )
}
