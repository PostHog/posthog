import './FieldSearch.css'

import { type ReactNode, useState } from 'react'

import {
    Autocomplete,
    AutocompleteInput,
    AutocompleteItem,
    AutocompleteList,
    AutocompleteStatus,
    Button,
} from '@posthog/quill'

import { type OptionsLoader, useSearchedOptions } from './useSearchedOptions'

export type FieldOption = {
    key: string
    label: string
    id?: string
    detail?: string
}

export type FieldSearchProps<Option extends FieldOption> = {
    load: OptionsLoader<Option>
    onPick: (option: Option) => void
    placeholder?: string
    controls?: ReactNode
    filterOption?: (option: Option) => boolean
}

function statusText(loading: boolean, count: number): string | null {
    if (loading) {
        return 'Loading…'
    }
    return count === 0 ? 'Nothing matches' : null
}

export function FieldSearch<Option extends FieldOption>({
    load,
    onPick,
    placeholder = 'Search fields',
    controls,
    filterOption,
}: FieldSearchProps<Option>): JSX.Element {
    const [search, setSearch] = useState('')
    const { options, loading, failed, retry } = useSearchedOptions(load, search)
    const visibleOptions = filterOption ? options.filter(filterOption) : options
    const [highlighted, setHighlighted] = useState<Option | undefined>()

    return (
        <div className="FieldSearch">
            <Autocomplete
                inline
                mode="none"
                items={visibleOptions}
                value={search}
                onValueChange={setSearch}
                itemToStringValue={(option: Option) => option.label}
                onItemHighlighted={(option: Option | undefined) => setHighlighted(option)}
            >
                <AutocompleteInput
                    placeholder={placeholder}
                    autoFocus
                    onKeyDown={(event) => {
                        // Enter with nothing highlighted takes the top match, as typing a name then Enter expects.
                        const option =
                            highlighted && visibleOptions.includes(highlighted) ? highlighted : visibleOptions[0]
                        if (event.key === 'Enter' && option) {
                            event.preventDefault()
                            onPick(option)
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
                    {(option: Option) => (
                        <AutocompleteItem
                            key={option.id ?? option.key}
                            value={option}
                            onClick={() => onPick(option)}
                            data-attr="dashboard-v2-field-option"
                        >
                            <span className="FieldSearch__name">
                                <span className="FieldSearch__label">{option.label}</span>
                                {option.label !== option.key && <span className="FieldSearch__key">{option.key}</span>}
                            </span>
                            {option.detail && <span className="FieldSearch__detail">{option.detail}</span>}
                        </AutocompleteItem>
                    )}
                </AutocompleteList>
            </Autocomplete>
        </div>
    )
}
